"""Configuration management with safe defaults and independent feature flags."""
from dataclasses import dataclass, field, asdict
import json
import os
from pathlib import Path


DEFAULT_CONFIG_PATH = os.environ.get(
    "EMBY_ENHANCER_CONFIG", "/etc/emby-enhancer/config.json"
)


@dataclass
class EnhancerConfig:
    emby_url: str = "http://127.0.0.1:8096"
    admin_credentials_path: str = "/root/emby-deploy/admin-credentials.json"
    emby_library_db: str = "/var/lib/emby/data/library.db"
    strm_sync_state_path: str = "/var/lib/emby-strm-sync/state.json"
    state_dir: str = "/var/lib/emby-enhancer"
    trigger_file: str = "/var/lib/emby-enhancer/inbox.trigger"
    library_roots: list = field(
        default_factory=lambda: [
            "/srv/emby/openlist/library_movies",
            "/srv/emby/openlist/library_series",
        ]
    )

    # Independent module feature flags
    enable_search: bool = True
    enable_multiversion: bool = True
    enable_mediainfo: bool = True
    enable_douban: bool = True
    enable_intro_skip: bool = True
    enable_memory_guard: bool = True
    enable_censorship_monitor: bool = True

    # Search engine tuning
    search_refresh_seconds: int = 180
    search_max_results: int = 60

    # MediaInfo auto-preprobe tuning
    mediainfo_delay_seconds: float = 1.5
    mediainfo_batch_limit: int = 30
    mediainfo_poll_seconds: int = 120

    # Douban enricher tuning (strictly rate-limited)
    douban_delay_seconds: float = 4.0
    douban_batch_limit: int = 15
    douban_poll_seconds: int = 300
    douban_write_rating_to_tagline: bool = True

    # Intro/Outro skip tuning
    intro_delay_seconds: float = 1.5
    intro_batch_limit: int = 25
    intro_poll_seconds: int = 300

    # Memory watchdog guard tuning
    memory_limit_mb: int = 2200
    memory_check_seconds: int = 120
    memory_restart_cooldown_seconds: int = 3600

    # Censorship / takedown monitor & notifications (credentials live only in local config.json)
    censorship_poll_seconds: int = 300
    censorship_cooldown_seconds: int = 86400
    censorship_min_baseline_mb: int = 100
    censorship_max_replaced_mb: int = 30
    censorship_reverify_seconds: int = 900
    censorship_daily_mounts: list = field(default_factory=list)
    censorship_other_mounts: list = field(default_factory=list)
    censorship_daily_cycle_hours: float = 20.0
    censorship_other_cycle_hours: float = 84.0
    censorship_l1_refresh_hours: float = 24.0
    censorship_min_probe_interval_seconds: float = 2.5
    censorship_exclude_names: list = field(default_factory=lambda: [".cloud-transfer-staging", ".cloud-transfer"])
    censorship_ignore_missing_prefixes: list = field(default_factory=list)
    censorship_strm_reuse_prefix: str = ""
    censorship_max_cpu_pct: float = 70.0
    censorship_max_load1: float = 1.5
    censorship_min_avail_mem_mb: int = 550
    censorship_blackout_start: str = "02:50"
    censorship_blackout_end: str = "04:10"
    openlist_url: str = "http://127.0.0.1:5244"
    openlist_username: str = ""
    openlist_password: str = ""
    notify_astrbot_url: str = ""
    notify_astrbot_api_key: str = ""
    notify_astrbot_umo: str = ""
    notify_webhook_url: str = ""
    notify_webhook_token: str = ""

    # Daemon loop base sleep
    daemon_tick_seconds: int = 10

    @property
    def db_path(self) -> Path:
        return Path(self.state_dir) / "enhancer.sqlite3"

    @property
    def status_path(self) -> Path:
        return Path(self.state_dir) / "status.json"

    def to_dict(self) -> dict:
        return asdict(self)


def load_config(path: str | None = None) -> EnhancerConfig:
    cfg = EnhancerConfig()
    target = Path(path or DEFAULT_CONFIG_PATH)
    if target.exists():
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                valid_fields = set(cfg.to_dict().keys())
                for k, v in raw.items():
                    if k in valid_fields:
                        setattr(cfg, k, v)
        except Exception:
            pass
    return cfg
