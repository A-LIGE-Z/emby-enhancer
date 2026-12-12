"""Independent SQLite state and persistent cache for emby-enhancer.

Never touches Emby's internal tokenizer or schema. All caches live under
/var/lib/emby-enhancer/enhancer.sqlite3 with WAL mode enabled.
"""
import json
from pathlib import Path
import sqlite3
import threading
import time


SCHEMA = """
CREATE TABLE IF NOT EXISTS mediainfo_cache (
    strm_key TEXT PRIMARY KEY,
    item_name TEXT,
    container TEXT,
    size_bytes INTEGER,
    runtime_ticks INTEGER,
    streams_json TEXT NOT NULL,
    quality_tag TEXT,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS douban_cache (
    cache_key TEXT PRIMARY KEY,
    douban_id TEXT,
    title TEXT,
    rating REAL,
    summary TEXT,
    poster_url TEXT,
    status TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS intro_cache (
    episode_key TEXT PRIMARY KEY,
    source TEXT,
    intro_start REAL,
    intro_end REAL,
    credits_start REAL,
    credits_end REAL,
    status TEXT NOT NULL,
    applied_item_id TEXT,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS kv_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS file_baseline (
    cloud_path TEXT PRIMARY KEY,
    group_name TEXT,
    baseline_size INTEGER NOT NULL,
    last_seen_size INTEGER NOT NULL,
    last_seen_at REAL NOT NULL,
    status TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS censorship_alerts (
    file_key TEXT PRIMARY KEY,
    group_name TEXT,
    reason TEXT NOT NULL,
    detail TEXT,
    status TEXT NOT NULL,
    notified_at REAL NOT NULL
);
"""


class StateDB:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self):
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(SCHEMA)
                conn.commit()
            finally:
                conn.close()

    # --- MediaInfo cache ---
    def get_mediainfo(self, strm_key: str) -> dict | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM mediainfo_cache WHERE strm_key = ?", (strm_key,)
                ).fetchone()
                if not row:
                    return None
                d = dict(row)
                d["streams"] = json.loads(d.pop("streams_json") or "[]")
                return d
            finally:
                conn.close()

    def put_mediainfo(
        self,
        strm_key: str,
        item_name: str,
        container: str,
        size_bytes: int,
        runtime_ticks: int,
        streams: list,
        quality_tag: str,
    ):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO mediainfo_cache
                        (strm_key, item_name, container, size_bytes, runtime_ticks, streams_json, quality_tag, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(strm_key) DO UPDATE SET
                        item_name=excluded.item_name,
                        container=excluded.container,
                        size_bytes=excluded.size_bytes,
                        runtime_ticks=excluded.runtime_ticks,
                        streams_json=excluded.streams_json,
                        quality_tag=excluded.quality_tag,
                        updated_at=excluded.updated_at
                    """,
                    (
                        strm_key,
                        item_name,
                        container or "",
                        int(size_bytes or 0),
                        int(runtime_ticks or 0),
                        json.dumps(streams or [], ensure_ascii=False),
                        quality_tag or "",
                        time.time(),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    # --- Douban cache ---
    def get_douban(self, cache_key: str) -> dict | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM douban_cache WHERE cache_key = ?", (cache_key,)
                ).fetchone()
                return dict(row) if row else None
            finally:
                conn.close()

    def put_douban(
        self,
        cache_key: str,
        status: str,
        douban_id: str = "",
        title: str = "",
        rating: float | None = None,
        summary: str = "",
        poster_url: str = "",
    ):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO douban_cache
                        (cache_key, douban_id, title, rating, summary, poster_url, status, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(cache_key) DO UPDATE SET
                        douban_id=excluded.douban_id,
                        title=excluded.title,
                        rating=excluded.rating,
                        summary=excluded.summary,
                        poster_url=excluded.poster_url,
                        status=excluded.status,
                        updated_at=excluded.updated_at
                    """,
                    (
                        cache_key,
                        douban_id or "",
                        title or "",
                        rating,
                        summary or "",
                        poster_url or "",
                        status,
                        time.time(),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    # --- Intro/Outro cache ---
    def get_intro(self, episode_key: str) -> dict | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM intro_cache WHERE episode_key = ?", (episode_key,)
                ).fetchone()
                return dict(row) if row else None
            finally:
                conn.close()

    def put_intro(
        self,
        episode_key: str,
        status: str,
        source: str = "",
        intro_start: float | None = None,
        intro_end: float | None = None,
        credits_start: float | None = None,
        credits_end: float | None = None,
        applied_item_id: str = "",
    ):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO intro_cache
                        (episode_key, source, intro_start, intro_end, credits_start, credits_end, status, applied_item_id, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(episode_key) DO UPDATE SET
                        source=excluded.source,
                        intro_start=excluded.intro_start,
                        intro_end=excluded.intro_end,
                        credits_start=excluded.credits_start,
                        credits_end=excluded.credits_end,
                        status=excluded.status,
                        applied_item_id=excluded.applied_item_id,
                        updated_at=excluded.updated_at
                    """,
                    (
                        episode_key,
                        source or "",
                        intro_start,
                        intro_end,
                        credits_start,
                        credits_end,
                        status,
                        str(applied_item_id or ""),
                        time.time(),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    # --- Metadata & stats ---
    def set_meta(self, key: str, value):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO kv_meta(key, value, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
                    """,
                    (key, json.dumps(value, ensure_ascii=False), time.time()),
                )
                conn.commit()
            finally:
                conn.close()

    def get_meta(self, key: str, default=None):
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT value FROM kv_meta WHERE key = ?", (key,)).fetchone()
                return json.loads(row["value"]) if row else default
            finally:
                conn.close()

    # --- Censorship baseline & alerts ---
    def all_file_baselines(self) -> dict[str, dict]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM file_baseline").fetchall()
                return {r["cloud_path"]: dict(r) for r in rows}
            finally:
                conn.close()

    def upsert_file_baselines_bulk(self, rows: list[tuple]):
        if not rows:
            return
        with self._lock:
            conn = self._connect()
            try:
                conn.executemany(
                    """
                    INSERT INTO file_baseline
                        (cloud_path, group_name, baseline_size, last_seen_size, last_seen_at, status)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(cloud_path) DO UPDATE SET
                        group_name=excluded.group_name,
                        baseline_size=excluded.baseline_size,
                        last_seen_size=excluded.last_seen_size,
                        last_seen_at=excluded.last_seen_at,
                        status=excluded.status
                    """,
                    rows,
                )
                conn.commit()
            finally:
                conn.close()

    def get_censorship_alert(self, file_key: str) -> dict | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM censorship_alerts WHERE file_key = ?", (file_key,)
                ).fetchone()
                return dict(row) if row else None
            finally:
                conn.close()

    def put_censorship_alert(
        self,
        file_key: str,
        group_name: str,
        reason: str,
        detail: str,
        status: str,
        notified_at: float,
    ):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    INSERT INTO censorship_alerts
                        (file_key, group_name, reason, detail, status, notified_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(file_key) DO UPDATE SET
                        group_name=excluded.group_name,
                        reason=excluded.reason,
                        detail=excluded.detail,
                        status=excluded.status,
                        notified_at=excluded.notified_at
                    """,
                    (file_key, group_name, reason, detail, status, notified_at),
                )
                conn.commit()
            finally:
                conn.close()

    def mark_censorship_recovered(self, file_key: str, recovered_at: float):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "UPDATE censorship_alerts SET status='recovered', notified_at=? WHERE file_key=?",
                    (recovered_at, file_key),
                )
                conn.commit()
            finally:
                conn.close()

    def recent_censorship_alerts(self, limit: int = 20) -> list[dict]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT group_name, reason, detail, status, notified_at FROM censorship_alerts WHERE status='alerted' ORDER BY notified_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def summary_stats(self) -> dict:
        with self._lock:
            conn = self._connect()
            try:
                mi = conn.execute("SELECT COUNT(*) FROM mediainfo_cache").fetchone()[0]
                db_ok = conn.execute("SELECT COUNT(*) FROM douban_cache WHERE status='ok'").fetchone()[0]
                db_all = conn.execute("SELECT COUNT(*) FROM douban_cache").fetchone()[0]
                in_ok = conn.execute("SELECT COUNT(*) FROM intro_cache WHERE status='ok'").fetchone()[0]
                in_all = conn.execute("SELECT COUNT(*) FROM intro_cache").fetchone()[0]
                bl_all = conn.execute("SELECT COUNT(*) FROM file_baseline").fetchone()[0]
                cs_active = conn.execute("SELECT COUNT(*) FROM censorship_alerts WHERE status='alerted'").fetchone()[0]
                return {
                    "mediainfo_cached": mi,
                    "douban_matched": db_ok,
                    "douban_total": db_all,
                    "intro_matched": in_ok,
                    "intro_total": in_all,
                    "baseline_files": bl_all,
                    "active_censorship_alerts": cs_active,
                }
            finally:
                conn.close()
