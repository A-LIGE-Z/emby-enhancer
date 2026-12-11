"""Emby server memory & service watchdog with playback-safe graceful restart."""
import logging
import subprocess
import time

from .config import EnhancerConfig
from .emby_client import EmbyClient

LOG = logging.getLogger("emby-enhancer.guard")


def read_emby_rss_mb() -> float:
    """Read current RSS memory (MiB) of EmbyServer process via /proc."""
    try:
        out = subprocess.check_output(["pgrep", "-f", "EmbyServer"], text=True, timeout=5).strip()
        if not out:
            return 0.0
        total_kb = 0
        for pid in out.splitlines():
            pid = pid.strip()
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/status", "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if line.startswith("VmRSS:"):
                            total_kb += int(line.split()[1])
                            break
            except OSError:
                pass
        return round(total_kb / 1024.0, 1)
    except Exception:
        return 0.0


def read_supervisor_emby_states() -> dict:
    states = {}
    try:
        out = subprocess.check_output(
            ["supervisorctl", "-c", "/etc/supervisord.conf", "status"],
            text=True,
            timeout=10,
            stderr=subprocess.STDOUT,
        )
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and any(k in parts[0] for k in ("emby", "openlist")):
                states[parts[0]] = parts[1]
    except Exception:
        pass
    return states


class MemoryGuard:
    def __init__(self, cfg: EnhancerConfig, client: EmbyClient):
        self.cfg = cfg
        self.client = client
        self._last_restart_ts = 0.0

    def check(self) -> dict:
        rss_mb = read_emby_rss_mb()
        services = read_supervisor_emby_states()
        active_sessions = []
        try:
            active_sessions = self.client.get_active_sessions()
        except Exception:
            pass

        result = {
            "emby_rss_mb": rss_mb,
            "memory_limit_mb": self.cfg.memory_limit_mb,
            "active_playback_sessions": len(active_sessions),
            "services": services,
            "restarted": False,
        }
        if not self.cfg.enable_memory_guard:
            return result

        now = time.time()
        if rss_mb >= self.cfg.memory_limit_mb:
            if active_sessions:
                LOG.info(
                    "Emby RSS %.1fMB >= %dMB, deferring restart (%d active playback sessions)",
                    rss_mb, self.cfg.memory_limit_mb, len(active_sessions),
                )
            elif (now - self._last_restart_ts) >= self.cfg.memory_restart_cooldown_seconds:
                LOG.warning(
                    "Emby RSS %.1fMB >= %dMB with 0 active sessions; triggering graceful restart",
                    rss_mb, self.cfg.memory_limit_mb,
                )
                try:
                    subprocess.run(
                        ["supervisorctl", "-c", "/etc/supervisord.conf", "restart", "emby-server"],
                        check=True,
                        timeout=60,
                    )
                    self._last_restart_ts = now
                    result["restarted"] = True
                except Exception as exc:
                    LOG.error("Graceful Emby restart failed: %s", exc)
        return result
