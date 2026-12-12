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
    status TEXT NOT NULL,
    mount_root TEXT DEFAULT '',
    tier TEXT DEFAULT 'daily',
    last_deep_checked_at REAL DEFAULT 0,
    pending_reason TEXT DEFAULT '',
    pending_detail TEXT DEFAULT '',
    pending_since REAL DEFAULT 0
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
                # Safe online migration for existing file_baseline tables
                existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(file_baseline)").fetchall()}
                migrations = [
                    ("mount_root", "TEXT DEFAULT ''"),
                    ("tier", "TEXT DEFAULT 'daily'"),
                    ("last_deep_checked_at", "REAL DEFAULT 0"),
                    ("pending_reason", "TEXT DEFAULT ''"),
                    ("pending_detail", "TEXT DEFAULT ''"),
                    ("pending_since", "REAL DEFAULT 0"),
                ]
                for col, col_def in migrations:
                    if col not in existing_cols:
                        conn.execute(f"ALTER TABLE file_baseline ADD COLUMN {col} {col_def}")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_fb_tier_deep ON file_baseline(tier, status, last_deep_checked_at)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_fb_pending ON file_baseline(pending_since) WHERE pending_reason != ''")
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
    def all_file_baselines(self, mount_root: str | None = None) -> dict[str, dict]:
        with self._lock:
            conn = self._connect()
            try:
                if mount_root:
                    rows = conn.execute(
                        "SELECT * FROM file_baseline WHERE mount_root = ? OR cloud_path LIKE ?",
                        (mount_root, mount_root.rstrip("/") + "/%"),
                    ).fetchall()
                else:
                    rows = conn.execute("SELECT * FROM file_baseline").fetchall()
                return {r["cloud_path"]: dict(r) for r in rows}
            finally:
                conn.close()

    def upsert_file_baselines_bulk(self, rows: list[tuple]):
        """Accepts 6-tuple (legacy) or 8-tuple (cloud_path, group_name, baseline_size, last_seen_size, last_seen_at, status, mount_root, tier)."""
        if not rows:
            return
        norm_rows = []
        for r in rows:
            if len(r) == 6:
                cp = r[0]
                parts = [p for p in cp.split("/") if p]
                mr = f"/{parts[0]}" if parts else ""
                norm_rows.append((*r, mr, "daily"))
            else:
                norm_rows.append(r[:8])
        with self._lock:
            conn = self._connect()
            try:
                conn.executemany(
                    """
                    INSERT INTO file_baseline
                        (cloud_path, group_name, baseline_size, last_seen_size, last_seen_at, status, mount_root, tier)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(cloud_path) DO UPDATE SET
                        group_name=excluded.group_name,
                        baseline_size=excluded.baseline_size,
                        last_seen_size=excluded.last_seen_size,
                        last_seen_at=excluded.last_seen_at,
                        status=excluded.status,
                        mount_root=CASE WHEN excluded.mount_root != '' THEN excluded.mount_root ELSE file_baseline.mount_root END,
                        tier=excluded.tier
                    """,
                    norm_rows,
                )
                conn.commit()
            finally:
                conn.close()

    def set_file_pending(self, cloud_path: str, reason: str, detail: str, since: float):
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    "UPDATE file_baseline SET pending_reason=?, pending_detail=?, pending_since=? WHERE cloud_path=?",
                    (reason, detail, since, cloud_path),
                )
                conn.commit()
            finally:
                conn.close()

    def clear_file_pending(self, cloud_path: str, deep_checked_at: float | None = None, new_status: str | None = None):
        with self._lock:
            conn = self._connect()
            try:
                if deep_checked_at is not None and new_status is not None:
                    conn.execute(
                        "UPDATE file_baseline SET pending_reason='', pending_detail='', pending_since=0, last_deep_checked_at=?, status=? WHERE cloud_path=?",
                        (deep_checked_at, new_status, cloud_path),
                    )
                elif deep_checked_at is not None:
                    conn.execute(
                        "UPDATE file_baseline SET pending_reason='', pending_detail='', pending_since=0, last_deep_checked_at=? WHERE cloud_path=?",
                        (deep_checked_at, cloud_path),
                    )
                else:
                    conn.execute(
                        "UPDATE file_baseline SET pending_reason='', pending_detail='', pending_since=0 WHERE cloud_path=?",
                        (cloud_path,),
                    )
                conn.commit()
            finally:
                conn.close()

    def mark_deep_checked(self, cloud_path: str, checked_at: float, real_size: int | None = None):
        with self._lock:
            conn = self._connect()
            try:
                if real_size is not None and real_size > 0:
                    conn.execute(
                        "UPDATE file_baseline SET last_deep_checked_at=?, last_seen_size=?, pending_reason='', pending_detail='', pending_since=0, status='ok' WHERE cloud_path=?",
                        (checked_at, real_size, cloud_path),
                    )
                else:
                    conn.execute(
                        "UPDATE file_baseline SET last_deep_checked_at=?, pending_reason='', pending_detail='', pending_since=0, status='ok' WHERE cloud_path=?",
                        (checked_at, cloud_path),
                    )
                conn.commit()
            finally:
                conn.close()

    def list_due_pending(self, now: float, reverify_seconds: int, limit: int = 5) -> list[dict]:
        cutoff = now - reverify_seconds
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM file_baseline WHERE pending_reason != '' AND pending_since > 0 AND pending_since <= ? ORDER BY pending_since ASC LIMIT ?",
                    (cutoff, limit),
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def next_deep_check_file(self, tier: str, stale_before: float) -> dict | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT * FROM file_baseline
                    WHERE tier = ? AND status = 'ok' AND (pending_reason = '' OR pending_reason IS NULL)
                      AND last_deep_checked_at < ?
                    ORDER BY last_deep_checked_at ASC
                    LIMIT 1
                    """,
                    (tier, stale_before),
                ).fetchone()
                return dict(row) if row else None
            finally:
                conn.close()

    def tier_scan_stats(self, now: float, daily_window_sec: float = 86400, other_window_sec: float = 345600) -> dict:
        with self._lock:
            conn = self._connect()
            try:
                out = {}
                for tier, win in (("daily", daily_window_sec), ("cycle4d", other_window_sec)):
                    total = conn.execute("SELECT COUNT(*) FROM file_baseline WHERE tier = ? AND status != 'removed'", (tier,)).fetchone()[0]
                    fresh = conn.execute(
                        "SELECT COUNT(*) FROM file_baseline WHERE tier = ? AND status = 'ok' AND last_deep_checked_at >= ?",
                        (tier, now - win),
                    ).fetchone()[0]
                    pending = conn.execute(
                        "SELECT COUNT(*) FROM file_baseline WHERE tier = ? AND pending_reason != ''",
                        (tier,),
                    ).fetchone()[0]
                    pct = round((fresh / total * 100.0), 1) if total else 0.0
                    out[tier] = {"total": total, "checked_in_window": fresh, "pending_reverify": pending, "progress_pct": pct}
                return out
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
