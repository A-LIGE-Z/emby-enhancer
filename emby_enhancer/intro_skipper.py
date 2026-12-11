"""Automated Intro/Outro skip marker scraper (AniSkip + IntroDB) with non-intrusive proxy injection.

Queries public intro/outro timestamp APIs (AniSkip via Jikan MAL ID for anime,
IntroDB via IMDB/TMDB ID for TV series), caches results in StateDB (with negative
cache), and provides zero-DB-write Chapter marker injection for emby-302-proxy.
"""
import json
import logging
import time
import urllib.parse
import urllib.request

from .config import EnhancerConfig
from .emby_client import EmbyClient
from .state_db import StateDB

LOG = logging.getLogger("emby-enhancer.intro")

TICKS_PER_SEC = 10_000_000
NEGATIVE_TTL_SEC = 14 * 86400
UA = "Mozilla/5.0 (compatible; EmbyEnhancer/1.0)"


def build_intro_chapters(record: dict) -> list[dict]:
    """Convert a cached intro_cache row into Emby native Chapters DTO markers."""
    if not record or record.get("status") != "ok":
        return []
    chapters = []
    if record.get("intro_start") is not None and record.get("intro_end") is not None:
        s = max(0.0, float(record["intro_start"]))
        e = float(record["intro_end"])
        if e > s + 5.0:
            chapters.append({
                "StartPositionTicks": int(s * TICKS_PER_SEC),
                "Name": "IntroStart",
                "MarkerType": "IntroStart",
            })
            chapters.append({
                "StartPositionTicks": int(e * TICKS_PER_SEC),
                "Name": "IntroEnd",
                "MarkerType": "IntroEnd",
            })
    if record.get("credits_start") is not None:
        cs = max(0.0, float(record["credits_start"]))
        if cs > 60.0:
            chapters.append({
                "StartPositionTicks": int(cs * TICKS_PER_SEC),
                "Name": "CreditsStart",
                "MarkerType": "CreditsStart",
            })
    return chapters


def merge_chapters_with_intro(existing_chapters: list[dict], intro_record: dict) -> list[dict]:
    """Merge IntroStart/IntroEnd/CreditsStart markers into Emby's Chapters list without duplicating."""
    markers = build_intro_chapters(intro_record)
    if not markers:
        return existing_chapters
    existing = list(existing_chapters or [])
    existing_types = {str(c.get("MarkerType") or "") for c in existing if isinstance(c, dict)}
    added = False
    for m in markers:
        if m["MarkerType"] not in existing_types:
            existing.append(m)
            added = True
    if not added:
        return existing_chapters
    existing.sort(key=lambda c: int(c.get("StartPositionTicks") or 0))
    for idx, ch in enumerate(existing):
        if isinstance(ch, dict):
            ch["ChapterIndex"] = idx
    return existing


class IntroSkipper:
    def __init__(self, cfg: EnhancerConfig, db: StateDB, client: EmbyClient):
        self.cfg = cfg
        self.db = db
        self.client = client
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _get_json(self, url: str, timeout: int = 10) -> dict | None:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                if resp.status != 200:
                    return None
                return json.loads(resp.read().decode("utf-8", "replace"))
        except Exception:
            return None

    def resolve_mal_id(self, series_name: str, original_title: str = "") -> int | None:
        cache_key = f"mal_id:{original_title or series_name}"
        cached = self.db.get_meta(cache_key)
        if cached is not None:
            return cached if cached > 0 else None
        # 1. Try AniList GraphQL (fast, IPv4-friendly, returns idMal directly)
        gql = "query ($search: String) { Media(search: $search, type: ANIME) { idMal } }"
        for q in [q for q in (original_title, series_name) if q]:
            try:
                req = urllib.request.Request(
                    "https://graphql.anilist.co",
                    data=json.dumps({"query": gql, "variables": {"search": q}}).encode("utf-8"),
                    headers={"User-Agent": UA, "Content-Type": "application/json", "Accept": "application/json"},
                    method="POST",
                )
                with self._opener.open(req, timeout=10) as resp:
                    if resp.status == 200:
                        j = json.loads(resp.read().decode("utf-8", "replace"))
                        mid = ((j.get("data") or {}).get("Media") or {}).get("idMal")
                        if mid:
                            self.db.set_meta(cache_key, int(mid))
                            return int(mid)
            except Exception:
                pass
        # 2. Fallback to Jikan API
        for q in [q for q in (original_title, series_name) if q]:
            url = "https://api.jikan.moe/v4/anime?" + urllib.parse.urlencode({"q": q, "limit": 1})
            data = self._get_json(url, timeout=10)
            items = (data or {}).get("data") or []
            if items and items[0].get("mal_id"):
                mid = int(items[0]["mal_id"])
                self.db.set_meta(cache_key, mid)
                return mid
            time.sleep(0.5)
        self.db.set_meta(cache_key, 0)
        return None

    def fetch_aniskip(self, mal_id: int, ep_num: int, ep_length: float = 0.0) -> dict | None:
        url = (
            f"https://api.aniskip.com/v2/skip-times/{mal_id}/{ep_num}"
            f"?types=op&types=ed&episodeLength={int(ep_length)}"
        )
        data = self._get_json(url, timeout=10)
        if not data or not data.get("found"):
            return None
        out = {"source": "aniskip", "intro_start": None, "intro_end": None, "credits_start": None, "credits_end": None}
        for r in data.get("results") or []:
            iv = r.get("interval") or {}
            stype = r.get("skipType")
            if stype == "op" and iv.get("startTime") is not None and iv.get("endTime") is not None:
                out["intro_start"] = float(iv["startTime"])
                out["intro_end"] = float(iv["endTime"])
            elif stype == "ed" and iv.get("startTime") is not None:
                out["credits_start"] = float(iv["startTime"])
                out["credits_end"] = float(iv["endTime"]) if iv.get("endTime") is not None else None
        if out["intro_start"] is None and out["credits_start"] is None:
            return None
        return out

    def fetch_introdb(self, imdb_id: str, season: int, ep_num: int) -> dict | None:
        if not imdb_id:
            return None
        url = "https://api.introdb.app/intro?" + urllib.parse.urlencode(
            {"imdb_id": imdb_id, "season": season, "episode": ep_num}
        )
        data = self._get_json(url, timeout=10)
        if not data:
            return None
        start = data.get("start_sec") if data.get("start_sec") is not None else data.get("start")
        end = data.get("end_sec") if data.get("end_sec") is not None else data.get("end")
        if start is None or end is None:
            return None
        return {
            "source": "introdb",
            "intro_start": float(start),
            "intro_end": float(end),
            "credits_start": None,
            "credits_end": None,
        }

    def run_cycle(self) -> dict:
        if not self.cfg.enable_intro_skip:
            return {"enabled": False}
        res = self.client.get(
            "Items",
            params={
                "Recursive": "true",
                "IncludeItemTypes": "Series",
                "Fields": "OriginalTitle,ProviderIds,Path,Genres",
                "Limit": "500",
            },
            timeout=25,
        )
        series_list = res.get("Items") or []
        now = time.time()
        checked = 0
        matched = 0

        for s in series_list:
            if checked >= self.cfg.intro_batch_limit:
                break
            sid = str(s.get("Id") or "")
            sname = str(s.get("Name") or "")
            orig = str(s.get("OriginalTitle") or "")
            path = str(s.get("Path") or "")
            pids = s.get("ProviderIds") or {}
            imdb = str(pids.get("Imdb") or "")
            genres = set(s.get("Genres") or [])
            is_anime = bool(
                ("日漫" in path) or ("国漫" in path) or ("美漫" in path)
                or ("动画" in genres) or ("Animation" in genres)
            )

            # Query episodes of this series
            eps_res = self.client.get(
                "Items",
                params={
                    "ParentId": sid,
                    "Recursive": "true",
                    "IncludeItemTypes": "Episode",
                    "Fields": "ProviderIds,RunTimeTicks",
                    "Limit": "200",
                },
                timeout=20,
            )
            eps = eps_res.get("Items") or []
            mal_id = None
            mal_looked_up = False

            for ep in eps:
                if checked >= self.cfg.intro_batch_limit:
                    break
                ep_id = str(ep.get("Id") or "")
                season_num = ep.get("ParentIndexNumber")
                ep_num = ep.get("IndexNumber")
                if not ep_id or not isinstance(ep_num, int) or ep_num <= 0:
                    continue
                season_num = int(season_num) if isinstance(season_num, int) and season_num > 0 else 1

                ep_key = f"item:{ep_id}"
                cached = self.db.get_intro(ep_key)
                if cached:
                    if cached["status"] == "ok":
                        continue
                    if (now - cached["updated_at"]) < NEGATIVE_TTL_SEC:
                        continue

                checked += 1
                hit = None
                if is_anime and season_num == 1:
                    if not mal_looked_up:
                        mal_id = self.resolve_mal_id(sname, orig)
                        mal_looked_up = True
                    if mal_id:
                        ep_len = (ep.get("RunTimeTicks") or 0) / TICKS_PER_SEC
                        hit = self.fetch_aniskip(mal_id, ep_num, ep_len)
                if hit is None and imdb:
                    hit = self.fetch_introdb(imdb, season_num, ep_num)

                if hit:
                    self.db.put_intro(
                        episode_key=ep_key,
                        status="ok",
                        source=hit["source"],
                        intro_start=hit["intro_start"],
                        intro_end=hit["intro_end"],
                        credits_start=hit["credits_start"],
                        credits_end=hit["credits_end"],
                        applied_item_id=ep_id,
                    )
                    matched += 1
                    LOG.info(
                        "Intro matched [%s] %s S%02dE%02d via %s (op=%s-%s, ed=%s)",
                        ep_id, sname, season_num, ep_num, hit["source"],
                        hit["intro_start"], hit["intro_end"], hit["credits_start"],
                    )
                else:
                    self.db.put_intro(episode_key=ep_key, status="miss", applied_item_id=ep_id)
                time.sleep(self.cfg.intro_delay_seconds)

        return {"checked": checked, "matched": matched}
