"""Non-intrusive, fail-open HTTP proxy hooks for emby-302-proxy.

Provides:
  1. Chinese / Pinyin / Traditional-Simplified / Folder-Alias / ID search enhancement
     for /Items, /Users/{uid}/Items, and /Search/Hints (fail-open to Emby).
  2. Multi-version quality beautification & sorting on PlaybackInfo MediaSources.
  3. Live /_enhancer/status JSON observability endpoint.
"""
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
import urllib.parse
import urllib.request

from .censorship_monitor import CensorshipMonitor
from .config import EnhancerConfig, load_config
from .emby_client import EmbyClient
from .intro_skipper import merge_chapters_with_intro
from .multiversion import beautify_media_sources
from .notifier import Notifier
from .search_engine import SearchEngine
from .state_db import StateDB

LOG = logging.getLogger("emby-enhancer.proxy")

RE_ITEMS_SEARCH = re.compile(r"^/(?:emby/)?(?:Users/[^/]+/)?Items/?$", re.I)
RE_SINGLE_ITEM = re.compile(r"^/(?:emby/)?Users/[^/]+/Items/(\d+)/?$", re.I)
RE_SEARCH_HINTS = re.compile(r"^/(?:emby/)?Search/Hints/?$", re.I)
INDEXED_TYPES = {"Movie", "Series", "BoxSet"}


def _get_q(query: dict, *names: str) -> str:
    lower_map = {k.lower(): v for k, v in query.items()}
    for n in names:
        vals = lower_map.get(n.lower())
        if vals and vals[0]:
            return vals[0]
    return ""


def _parse_types(raw: str) -> set[str] | None:
    if not raw:
        return None
    parts = {p.strip() for p in raw.split(",") if p.strip()}
    return parts or None


def _item_to_hint(item: dict) -> dict:
    tags = item.get("ImageTags") or {}
    hint = {
        "ItemId": item.get("Id"),
        "Id": item.get("Id"),
        "Name": item.get("Name"),
        "Type": item.get("Type"),
        "IsFolder": bool(item.get("IsFolder")),
    }
    if item.get("ProductionYear") is not None:
        hint["ProductionYear"] = item["ProductionYear"]
    if item.get("RunTimeTicks") is not None:
        hint["RunTimeTicks"] = item["RunTimeTicks"]
    if item.get("MediaType"):
        hint["MediaType"] = item["MediaType"]
    if tags.get("Primary"):
        hint["PrimaryImageTag"] = tags["Primary"]
    if tags.get("Thumb"):
        hint["ThumbImageTag"] = tags["Thumb"]
        hint["ThumbImageItemId"] = item.get("Id")
    backdrops = item.get("BackdropImageTags") or []
    if backdrops:
        hint["BackdropImageTag"] = backdrops[0]
        hint["BackdropImageItemId"] = item.get("Id")
    return hint


class ProxyEnhancer:
    def __init__(self, cfg: EnhancerConfig | None = None, emby_base: str = "http://127.0.0.1:8096"):
        self.cfg = cfg or load_config()
        self.emby_base = emby_base.rstrip("/")
        self.client = EmbyClient(
            base_url=self.emby_base,
            credentials_path=self.cfg.admin_credentials_path,
            device_id="emby-enhancer-proxy",
        )
        self.search_engine = SearchEngine()
        self.db = StateDB(self.cfg.db_path)
        self.notifier = Notifier(self.cfg)
        self.censorship = CensorshipMonitor(self.cfg, self.db, self.notifier)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._stop = threading.Event()
        self._last_trigger_mtime = 0.0
        self._search_hits = 0
        self._search_fallbacks = 0
        self._multiversion_hits = 0
        self._intro_injections = 0
        self._started = False

    def start(self):
        if self._started:
            return
        self._started = True
        t = threading.Thread(target=self._refresh_loop, name="enhancer-search-index", daemon=True)
        t.start()

    def refresh_search_index(self) -> int:
        if not self.cfg.enable_search:
            return 0
        try:
            res = self.client.get(
                "Items",
                params={
                    "Recursive": "true",
                    "IncludeItemTypes": "Movie,Series,BoxSet",
                    "Fields": "OriginalTitle,SortName,ProviderIds,Path,ProductionYear",
                    "Limit": "10000",
                },
                timeout=25,
            )
            items = res.get("Items") or []
            count = self.search_engine.build_index(items)
            LOG.info("Search index refreshed: %d items", count)
            return count
        except Exception as exc:
            LOG.warning("Search index refresh deferred: %s", exc)
            return 0

    def _refresh_loop(self):
        # Initial load quickly after proxy starts
        time.sleep(1.0)
        last_full = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            trig_changed = False
            try:
                tp = Path(self.cfg.trigger_file)
                if tp.exists():
                    mt = tp.stat().st_mtime
                    if mt > self._last_trigger_mtime:
                        self._last_trigger_mtime = mt
                        trig_changed = True
            except OSError:
                pass

            if trig_changed or (now - last_full) >= self.cfg.search_refresh_seconds:
                if self.refresh_search_index() > 0:
                    last_full = now
            self._stop.wait(15.0)

    def maybe_enhance_playback_info(self, data: dict) -> dict:
        if not self.cfg.enable_multiversion or not isinstance(data, dict):
            return data
        sources = data.get("MediaSources")
        if isinstance(sources, list) and len(sources) >= 2:
            try:
                data["MediaSources"] = beautify_media_sources(sources, only_when_multiple=True)
                self._multiversion_hits += 1
            except Exception as exc:
                LOG.warning("MultiVersion beautify skipped: %s", exc)
        return data

    def maybe_handle_item_detail(self, method: str, path: str, query_str: str, req_headers: dict) -> tuple[int, str, bytes] | None:
        """Enhance single item detail JSON with MultiVersion labels and cached Intro/Outro Chapters."""
        if method != "GET":
            return None
        if not (self.cfg.enable_multiversion or self.cfg.enable_intro_skip):
            return None
        m = RE_SINGLE_ITEM.match(path)
        if not m:
            return None
        item_id = m.group(1)

        # Fast-path check: only intercept when either intro marker exists for this item
        # or multiversion is enabled (tiny JSON payload, fast local loopback).
        intro_rec = self.db.get_intro(f"item:{item_id}") if self.cfg.enable_intro_skip else None
        has_intro = bool(intro_rec and intro_rec.get("status") == "ok")
        if not has_intro and not self.cfg.enable_multiversion:
            return None

        fwd_headers = {
            k: v for k, v in req_headers.items()
            if k.lower() not in ("host", "content-length", "connection", "accept-encoding", "transfer-encoding")
        }
        fwd_headers["Accept-Encoding"] = "identity"
        upstream_url = f"{self.emby_base}{path}" + (f"?{query_str}" if query_str else "")
        try:
            req = urllib.request.Request(upstream_url, headers=fwd_headers, method="GET")
            with self._opener.open(req, timeout=15) as resp:
                if resp.status != 200:
                    return None
                ct = resp.headers.get("Content-Type", "application/json")
                if "json" not in ct.lower():
                    return None
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:
            return None

        if not isinstance(data, dict):
            return None
        modified = False
        if self.cfg.enable_multiversion:
            sources = data.get("MediaSources")
            if isinstance(sources, list) and len(sources) >= 2:
                try:
                    data["MediaSources"] = beautify_media_sources(sources, only_when_multiple=True)
                    self._multiversion_hits += 1
                    modified = True
                except Exception:
                    pass
        if has_intro and data.get("Type") == "Episode":
            try:
                old_ch = data.get("Chapters") or []
                new_ch = merge_chapters_with_intro(old_ch, intro_rec)
                if new_ch is not old_ch:
                    data["Chapters"] = new_ch
                    self._intro_injections += 1
                    modified = True
            except Exception:
                pass
        if not modified:
            # Return the already-fetched response cleanly without a second upstream call
            body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return 200, "application/json; charset=utf-8", body
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return 200, "application/json; charset=utf-8", body

    def maybe_handle_search(self, method: str, path: str, query: dict, req_headers: dict) -> tuple[int, str, bytes] | None:
        """Intercept Emby search requests and return (status, content_type, body) or None to passthrough."""
        if not self.cfg.enable_search or method not in ("GET", "HEAD"):
            return None
        is_items = bool(RE_ITEMS_SEARCH.match(path))
        is_hints = bool(RE_SEARCH_HINTS.match(path))
        if not (is_items or is_hints):
            return None

        term = _get_q(query, "SearchTerm")
        if not term or len(term.strip()) < 1:
            return None

        # Ensure index is populated
        if self.search_engine.stats()["indexed_items"] == 0:
            self.refresh_search_index()
            if self.search_engine.stats()["indexed_items"] == 0:
                self._search_fallbacks += 1
                return None

        req_types = _parse_types(_get_q(query, "IncludeItemTypes"))
        if req_types is not None:
            effective_types = req_types & INDEXED_TYPES
            if not effective_types:
                # e.g. searching Person/Episode/Audio only -> native Emby
                self._search_fallbacks += 1
                return None
        else:
            effective_types = None

        try:
            start_index = max(0, int(_get_q(query, "StartIndex") or "0"))
        except ValueError:
            start_index = 0
        try:
            limit = max(1, min(100, int(_get_q(query, "Limit") or "50")))
        except ValueError:
            limit = 50

        matches = self.search_engine.search(
            term,
            include_types=effective_types,
            limit=max(self.cfg.search_max_results, start_index + limit),
        )
        if not matches:
            self._search_fallbacks += 1
            return None

        ranked_ids = [item.item_id for item, _ in matches]
        order_map = {iid: idx for idx, iid in enumerate(ranked_ids)}

        # Forward client's exact auth headers so Emby enforces native permissions & UserData!
        fwd_headers = {
            k: v for k, v in req_headers.items()
            if k.lower() not in ("host", "content-length", "connection", "accept-encoding", "transfer-encoding")
        }
        fwd_headers["Accept-Encoding"] = "identity"

        # Build upstream /Items query with Ids=<ranked_ids>
        clean_params = []
        for k, vals in query.items():
            kl = k.lower()
            if kl in ("searchterm", "ids", "startindex", "limit", "includeitemtypes"):
                continue
            for v in vals:
                clean_params.append((k, v))
        clean_params.append(("Ids", ",".join(ranked_ids)))
        clean_params.append(("Recursive", "true"))
        if is_hints:
            # Ensure we have fields needed to construct native SearchHints
            has_fields = any(k.lower() == "fields" for k, _ in clean_params)
            if not has_fields:
                clean_params.append(("Fields", "PrimaryImageAspectRatio,ProductionYear"))
            user_id = _get_q(query, "UserId")
            target_path = f"/emby/Users/{urllib.parse.quote(user_id)}/Items" if user_id else "/emby/Items"
        else:
            target_path = path

        upstream_url = f"{self.emby_base}{target_path}?{urllib.parse.urlencode(clean_params)}"
        try:
            req = urllib.request.Request(upstream_url, headers=fwd_headers, method="GET")
            with self._opener.open(req, timeout=12) as resp:
                if resp.status != 200:
                    self._search_fallbacks += 1
                    return None
                upstream_data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            LOG.warning("Search upstream Ids fetch fallback term=%r err=%s", term[:30], exc)
            self._search_fallbacks += 1
            return None

        items = upstream_data.get("Items") or []
        items.sort(key=lambda it: order_map.get(str(it.get("Id")), 999999))
        total = len(items)
        page = items[start_index : start_index + limit]
        self._search_hits += 1

        if is_hints:
            payload = {
                "SearchHints": [_item_to_hint(it) for it in page],
                "TotalRecordCount": total,
            }
        else:
            payload = {
                "Items": page,
                "TotalRecordCount": total,
            }
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return 200, "application/json; charset=utf-8", body

    def report_playback_failure(self, item_id: str, strm_url: str, error_text: str):
        """Non-blocking hook invoked when emby-302-proxy fails to resolve a STRM link."""
        if not self.cfg.enable_censorship_monitor:
            return
        def _bg():
            try:
                self.censorship.report_playback_blocked(item_id, strm_url, error_text)
            except Exception as exc:
                LOG.warning("Async playback censorship check failed: %s", exc)
        threading.Thread(target=_bg, name="enhancer-censor-report", daemon=True).start()

    def status_payload(self) -> dict:
        daemon_status = {}
        try:
            if self.cfg.status_path.exists():
                daemon_status = json.loads(self.cfg.status_path.read_text(encoding="utf-8"))
        except Exception:
            pass
        return {
            "ok": True,
            "features": {
                "search": self.cfg.enable_search,
                "multiversion": self.cfg.enable_multiversion,
                "mediainfo": self.cfg.enable_mediainfo,
                "douban": self.cfg.enable_douban,
                "intro_skip": self.cfg.enable_intro_skip,
                "memory_guard": self.cfg.enable_memory_guard,
                "censorship_monitor": self.cfg.enable_censorship_monitor,
            },
            "search": {
                **self.search_engine.stats(),
                "enhanced_hits": self._search_hits,
                "fallbacks": self._search_fallbacks,
            },
            "multiversion_beautified": self._multiversion_hits,
            "intro_injected": self._intro_injections,
            "recent_censorship_alerts": self.db.recent_censorship_alerts(limit=10),
            "censorship_tiers": self.db.tier_scan_stats(
                time.time(),
                daily_window_sec=self.cfg.censorship_daily_cycle_hours * 3600.0,
                other_window_sec=self.cfg.censorship_other_cycle_hours * 3600.0,
            ),
            "censorship_guard": (daemon_status.get("censorship") or {}).get("guard") or {},
            "daemon": daemon_status,
        }
