"""Persistent MediaInfo cache and automated low-priority pre-probing for STRM items.

- Persists probed stream metadata keyed by canonical cloud path (sign-independent).
- Automatically probes newly ingested Movies and Season-first Episodes via Emby's
  official PlaybackInfo API, yielding immediately whenever a user is actively playing.
"""
import logging
from pathlib import Path
import sqlite3
import time
import urllib.parse

from .config import EnhancerConfig
from .emby_client import EmbyClient
from .multiversion import describe_media_source
from .state_db import StateDB

LOG = logging.getLogger("emby-enhancer.mediainfo")


def canonical_strm_key(strm_path: str) -> str:
    """Read a .strm file and strip volatile query parameters (?sign=...) for a stable cache key."""
    try:
        raw = Path(strm_path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not raw:
        return ""
    parsed = urllib.parse.urlsplit(raw)
    return urllib.parse.unquote(parsed.path or raw)


class MediaInfoWorker:
    def __init__(self, cfg: EnhancerConfig, db: StateDB, client: EmbyClient):
        self.cfg = cfg
        self.db = db
        self.client = client
        self._attempt_cooldown: dict[int, float] = {}

    def snapshot_existing_from_emby(self, limit: int = 500) -> int:
        """Persist already-probed STRM items from Emby library.db into our sidecar SQLite cache."""
        db_path = Path(self.cfg.emby_library_db)
        if not db_path.exists():
            return 0
        saved = 0
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
        try:
            rows = con.execute(
                """
                SELECT m.Id, m.Name, m.Path, m.Container, m.Size, m.RunTimeTicks
                FROM MediaItems m
                WHERE m.type IN (5, 8)
                  AND m.Path LIKE '%.strm'
                  AND EXISTS (SELECT 1 FROM MediaStreams2 s WHERE s.ItemId = m.Id)
                ORDER BY m.Id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            for item_id, name, path, container, size, ticks in rows:
                key = canonical_strm_key(path)
                if not key:
                    continue
                if self.db.get_mediainfo(key) is not None:
                    continue
                srows = con.execute(
                    """
                    SELECT StreamIndex, StreamType, Codec, Language, Profile, Width, Height, BitRate, Channels, ChannelLayout, Title
                    FROM MediaStreams2 WHERE ItemId = ? ORDER BY StreamIndex
                    """,
                    (item_id,),
                ).fetchall()
                type_map = {1: "Audio", 2: "Video", 3: "Subtitle"}
                streams = [
                    {
                        "Index": r[0],
                        "Type": type_map.get(r[1], str(r[1])),
                        "Codec": r[2],
                        "Language": r[3],
                        "Profile": r[4],
                        "Width": r[5],
                        "Height": r[6],
                        "BitRate": r[7],
                        "Channels": r[8],
                        "ChannelLayout": r[9],
                        "DisplayTitle": r[10],
                    }
                    for r in srows
                ]
                _, tag = describe_media_source(
                    {"Name": name, "Path": path, "Size": size or 0, "MediaStreams": streams}
                )
                self.db.put_mediainfo(
                    strm_key=key,
                    item_name=name or "",
                    container=container or "",
                    size_bytes=size or 0,
                    runtime_ticks=ticks or 0,
                    streams=streams,
                    quality_tag=tag,
                )
                saved += 1
        finally:
            con.close()
        return saved

    def list_unprobed(self, limit: int = 30) -> list[tuple[int, str, str]]:
        """Return unprobed Movies first, then unprobed Season-first Episodes (skipping cached/cooldown items)."""
        db_path = Path(self.cfg.emby_library_db)
        if not db_path.exists():
            return []
        fetch_lim = max(limit * 8, 200)
        now = time.monotonic()
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
        try:
            movies = con.execute(
                """
                SELECT Id, Name, Path FROM MediaItems
                WHERE type = 5 AND Path LIKE '%.strm'
                  AND NOT EXISTS (SELECT 1 FROM MediaStreams2 s WHERE s.ItemId = MediaItems.Id)
                ORDER BY Id DESC
                LIMIT ?
                """,
                (fetch_lim,),
            ).fetchall()
            eps = con.execute(
                """
                SELECT Id, Name, Path FROM MediaItems
                WHERE type = 8 AND Path LIKE '%.strm'
                  AND IndexNumber = 1
                  AND NOT EXISTS (SELECT 1 FROM MediaStreams2 s WHERE s.ItemId = MediaItems.Id)
                ORDER BY Id DESC
                LIMIT ?
                """,
                (fetch_lim,),
            ).fetchall()
        finally:
            con.close()

        selected: list[tuple[int, str, str]] = []
        for item_id, name, path in list(movies) + list(eps):
            if len(selected) >= limit:
                break
            last_try = self._attempt_cooldown.get(item_id, 0.0)
            if last_try and (now - last_try) < 86400.0:
                continue
            key = canonical_strm_key(path)
            if key and self.db.get_mediainfo(key) is not None:
                self._attempt_cooldown[item_id] = now
                continue
            selected.append((item_id, name, path))
        return selected

    def run_cycle(self) -> dict:
        if not self.cfg.enable_mediainfo:
            return {"enabled": False}
        snap_count = self.snapshot_existing_from_emby(limit=600)

        # Yield immediately if someone is actively streaming
        try:
            if self.client.get_active_sessions():
                return {"snapshot_saved": snap_count, "probed": 0, "skipped": "active_playback"}
        except Exception:
            pass

        targets = self.list_unprobed(limit=self.cfg.mediainfo_batch_limit)
        if not targets:
            return {"snapshot_saved": snap_count, "probed": 0, "remaining": 0}

        _, user_id = self.client.ensure_token()
        probed = 0
        failed = 0
        for item_id, name, path in targets:
            # Re-check active playback before each probe
            try:
                if self.client.get_active_sessions():
                    break
            except Exception:
                pass
            self._attempt_cooldown[item_id] = time.monotonic()
            try:
                params = {"UserId": user_id} if user_id else {}
                data = self.client.post(f"Items/{item_id}/PlaybackInfo", params=params, body={}, timeout=45)
                sources = data.get("MediaSources") or []
                if sources and (sources[0].get("MediaStreams") or []):
                    ms = sources[0]
                    key = canonical_strm_key(path)
                    if key:
                        _, tag = describe_media_source(ms)
                        self.db.put_mediainfo(
                            strm_key=key,
                            item_name=name or "",
                            container=ms.get("Container") or "",
                            size_bytes=ms.get("Size") or 0,
                            runtime_ticks=ms.get("RunTimeTicks") or 0,
                            streams=ms.get("MediaStreams") or [],
                            quality_tag=tag,
                        )
                    probed += 1
                    LOG.info("Auto-probed id=%s name=%s", item_id, name)
                else:
                    failed += 1
            except Exception as exc:
                failed += 1
                LOG.warning("Auto-probe deferred id=%s (%s)", item_id, type(exc).__name__)
            time.sleep(self.cfg.mediainfo_delay_seconds)

        return {"snapshot_saved": snap_count, "probed": probed, "failed": failed}
