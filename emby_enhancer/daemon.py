"""Unified automated background daemon for emby-enhancer.

Event-driven (watches /var/lib/emby-enhancer/inbox.trigger touched by inbox_organizer)
plus low-frequency periodic sweeps. Runs at lowest CPU priority (nice 19) and never
blocks STRM sync, library ingest, or user playback.
"""
import argparse
import json
import logging
import os
from pathlib import Path
import signal
import sys
import threading
import time

from .censorship_monitor import CensorshipMonitor
from .config import load_config
from .douban_enricher import DoubanEnricher
from .emby_client import EmbyClient
from .guard_monitor import MemoryGuard
from .intro_skipper import IntroSkipper
from .mediainfo_worker import MediaInfoWorker
from .notifier import Notifier
from .state_db import StateDB

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
LOG = logging.getLogger("emby-enhancer.daemon")


class EnhancerDaemon:
    def __init__(self, config_path: str | None = None):
        self.cfg = load_config(config_path)
        Path(self.cfg.state_dir).mkdir(parents=True, exist_ok=True)
        self.db = StateDB(self.cfg.db_path)
        self.client = EmbyClient(
            base_url=self.cfg.emby_url,
            credentials_path=self.cfg.admin_credentials_path,
            device_id="emby-enhancer-daemon",
        )
        self.mediainfo = MediaInfoWorker(self.cfg, self.db, self.client)
        self.douban = DoubanEnricher(self.cfg, self.db, self.client)
        self.intro = IntroSkipper(self.cfg, self.db, self.client)
        self.guard = MemoryGuard(self.cfg, self.client)
        self.notifier = Notifier(self.cfg)
        self.censorship = CensorshipMonitor(self.cfg, self.db, self.notifier, emby_client=self.client)
        self._stop = threading.Event()
        self._last_trigger = 0.0
        self._status = {
            "started_at": time.time(),
            "last_tick": 0.0,
            "mediainfo": {},
            "douban": {},
            "intro": {},
            "guard": {},
            "censorship": {},
            "db": {},
        }

    def stop(self, *_args):
        LOG.info("Shutdown signal received; stopping emby-enhancer daemon...")
        self._stop.set()

    def _write_status(self):
        self._status["last_tick"] = time.time()
        self._status["db"] = self.db.summary_stats()
        tmp = self.cfg.status_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._status, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.cfg.status_path)

    def _trigger_fired(self) -> bool:
        try:
            tp = Path(self.cfg.trigger_file)
            if tp.exists():
                mt = tp.stat().st_mtime
                if mt > self._last_trigger:
                    self._last_trigger = mt
                    return True
        except OSError:
            pass
        return False

    def run_once(self) -> dict:
        for name, fn in (
            ("guard", self.guard.check),
            ("censorship", self.censorship.run_cycle),
            ("mediainfo", self.mediainfo.run_cycle),
            ("douban", self.douban.run_cycle),
            ("intro", self.intro.run_cycle),
        ):
            try:
                self._status[name] = fn()
            except Exception as exc:
                LOG.warning("Module %s cycle error: %s", name, exc)
                self._status[name] = {"error": str(exc)}
        self._write_status()
        return self._status

    def run_forever(self):
        LOG.info("emby-enhancer daemon started (state_dir=%s)", self.cfg.state_dir)
        last_mi = 0.0
        last_db = 0.0
        last_in = 0.0
        last_gd = 0.0
        last_cs = 0.0

        while not self._stop.is_set():
            now = time.monotonic()
            triggered = self._trigger_fired()
            if triggered:
                LOG.info("Inbox trigger detected; scheduling immediate incremental enhancement")

            if (now - last_gd) >= self.cfg.memory_check_seconds:
                try:
                    self._status["guard"] = self.guard.check()
                except Exception as exc:
                    LOG.warning("Guard check failed: %s", exc)
                last_gd = time.monotonic()

            if triggered or (now - last_cs) >= self.cfg.censorship_poll_seconds:
                try:
                    self._status["censorship"] = self.censorship.run_cycle()
                except Exception as exc:
                    LOG.warning("Censorship check failed: %s", exc)
                last_cs = time.monotonic()

            if self._stop.is_set():
                break

            # Dynamically paced single-file L2 deep check & 15-min double-confirm step (yields under load)
            try:
                step_res = self.censorship.run_deep_step()
                cs_slot = self._status.setdefault("censorship", {})
                cs_slot["guard"] = self.censorship.guard_snapshot()
                if step_res and step_res.get("action") != "idle":
                    cs_slot["last_deep_step"] = step_res
            except Exception as exc:
                LOG.warning("Censorship deep step failed: %s", exc)
            self._write_status()

            if triggered or (now - last_mi) >= self.cfg.mediainfo_poll_seconds:
                try:
                    self._status["mediainfo"] = self.mediainfo.run_cycle()
                except Exception as exc:
                    LOG.warning("MediaInfo cycle failed: %s", exc)
                last_mi = time.monotonic()

            if self._stop.is_set():
                break

            if triggered or (now - last_db) >= self.cfg.douban_poll_seconds:
                try:
                    self._status["douban"] = self.douban.run_cycle()
                except Exception as exc:
                    LOG.warning("Douban cycle failed: %s", exc)
                last_db = time.monotonic()

            if self._stop.is_set():
                break

            if triggered or (now - last_in) >= self.cfg.intro_poll_seconds:
                try:
                    self._status["intro"] = self.intro.run_cycle()
                except Exception as exc:
                    LOG.warning("Intro cycle failed: %s", exc)
                last_in = time.monotonic()

            self._write_status()
            sleep_sec = self.censorship.next_sleep_seconds(self.cfg.daemon_tick_seconds)
            self._stop.wait(sleep_sec)


def main():
    parser = argparse.ArgumentParser(description="emby-enhancer automated background daemon")
    parser.add_argument("--config", default=None, help="Path to config.json")
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    parser.add_argument("--test-notify", action="store_true", help="Send a test alert notification and exit")
    args = parser.parse_args()

    daemon = EnhancerDaemon(args.config)
    signal.signal(signal.SIGTERM, daemon.stop)
    signal.signal(signal.SIGINT, daemon.stop)

    if args.test_notify:
        stats = daemon.db.summary_stats()
        res = daemon.notifier.send(
            "✅ Emby 资源和谐监控通知测试",
            (
                f"推送通道已连通！当前已纳管基线文件 {stats.get('baseline_files', 0)} 个，"
                f"MediaInfo 缓存 {stats.get('mediainfo_cached', 0)} 条。\n"
                "监测范围：文件消失下架 / 大小骤降疑似替换为违规提示片 / 点播 302 报错拦截（24 小时防刷屏去重）。"
            ),
            level="info",
        )
        print(json.dumps({"ok": any(v.get("ok") for v in res.values()), "channels": res}, ensure_ascii=False))
        return

    if args.once:
        res = daemon.run_once()
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        daemon.run_forever()


if __name__ == "__main__":
    main()
