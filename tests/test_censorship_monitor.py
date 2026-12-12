"""Unit tests for CensorshipMonitor (soft/hard takedown, playback failure, cooldown, outage guard)."""
import json
from pathlib import Path
import tempfile
import unittest

from emby_enhancer.censorship_monitor import CensorshipMonitor, is_size_collapsed
from emby_enhancer.config import EnhancerConfig
from emby_enhancer.state_db import StateDB


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send(self, title, message, level="warning"):
        self.sent.append((title, message, level))
        return {"fake": {"ok": True}}


class CensorshipMonitorTests(unittest.TestCase):
    def _make(self, td: str):
        cfg = EnhancerConfig(
            state_dir=td,
            strm_sync_state_path=str(Path(td) / "strm_state.json"),
            censorship_cooldown_seconds=86400,
        )
        db = StateDB(cfg.db_path)
        notifier = FakeNotifier()
        mon = CensorshipMonitor(cfg, db, notifier)
        return cfg, db, notifier, mon

    def _write_state(self, path: str, files: dict):
        Path(path).write_text(json.dumps({"files": files}, ensure_ascii=False), encoding="utf-8")

    def test_size_collapse_detector(self):
        # 4 GB -> 1.5 MB warning clip => soft censorship
        self.assertTrue(is_size_collapsed(4 * 1024**3, int(1.5 * 1024**2)))
        # 4 GB -> 0 B => soft censorship
        self.assertTrue(is_size_collapsed(4 * 1024**3, 0))
        # 50 MB small clip -> 10 MB => below 100 MB threshold, ignore
        self.assertFalse(is_size_collapsed(50 * 1024**2, 10 * 1024**2))
        # 4 GB -> 3.8 GB remux replacement => normal
        self.assertFalse(is_size_collapsed(4 * 1024**3, int(3.8 * 1024**3)))

    def test_soft_and_hard_censorship_with_dedup_and_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            cfg, db, notifier, mon = self._make(td)
            files = {
                "/drive/movies/权力的游戏/S01E01.mkv": {"size": 4_500_000_000, "target": "权力的游戏/S01E01.mkv.strm"},
                "/drive/movies/权力的游戏/S01E02.mkv": {"size": 4_200_000_000, "target": "权力的游戏/S01E02.mkv.strm"},
                "/drive/movies/盗梦空间/Inception.mkv": {"size": 50_000_000_000, "target": "盗梦空间/Inception.mkv.strm"},
            }
            self._write_state(cfg.strm_sync_state_path, files)
            # 1st run bootstraps baseline without false alerts
            r1 = mon.run_cycle()
            self.assertEqual(r1["initialized"], 3)
            self.assertEqual(len(notifier.sent), 0)

            # 2nd run: S01E01 replaced with 1.2 MB warning clip, S01E02 vanished (hard censored)
            files2 = {
                "/drive/movies/权力的游戏/S01E01.mkv": {"size": 1_200_000, "target": "权力的游戏/S01E01.mkv.strm"},
                "/drive/movies/盗梦空间/Inception.mkv": {"size": 50_000_000_000, "target": "盗梦空间/Inception.mkv.strm"},
            }
            self._write_state(cfg.strm_sync_state_path, files2)
            r2 = mon.run_cycle()
            self.assertEqual(r2["new_alerts"], 2)
            # Both episodes belong to 权力的游戏 -> aggregated into 1 single notification!
            self.assertEqual(len(notifier.sent), 1)
            self.assertIn("权力的游戏", notifier.sent[0][1])
            self.assertIn("共 2 个文件异常", notifier.sent[0][1])

            # 3rd run immediately after -> deduplicated by 24h cooldown!
            r3 = mon.run_cycle()
            self.assertEqual(r3["new_alerts"], 0)
            self.assertEqual(len(notifier.sent), 1)

            # 4th run: S01E01 restored to 4.5 GB -> marked recovered
            files3 = {
                "/drive/movies/权力的游戏/S01E01.mkv": {"size": 4_500_000_000, "target": "权力的游戏/S01E01.mkv.strm"},
                "/drive/movies/盗梦空间/Inception.mkv": {"size": 50_000_000_000, "target": "盗梦空间/Inception.mkv.strm"},
            }
            self._write_state(cfg.strm_sync_state_path, files3)
            r4 = mon.run_cycle()
            self.assertEqual(r4["recovered"], 1)

    def test_bulk_outage_guard_prevents_false_censorship_flood(self):
        with tempfile.TemporaryDirectory() as td:
            cfg, db, notifier, mon = self._make(td)
            files = {f"/drive/movies/Show{i}/ep1.mkv": {"size": 2_000_000_000, "target": f"Show{i}/ep1.mkv.strm"} for i in range(60)}
            self._write_state(cfg.strm_sync_state_path, files)
            mon.run_cycle()

            # 30 of 60 files vanish suddenly (50% >= 20%) -> outage alert, NOT censorship flood
            half = dict(list(files.items())[:30])
            self._write_state(cfg.strm_sync_state_path, half)
            r = mon.run_cycle()
            self.assertTrue(r.get("bulk_outage"))
            self.assertEqual(len(notifier.sent), 1)
            self.assertIn("网盘连接异常", notifier.sent[0][0])

    def test_realtime_playback_blocked_alert_and_cooldown(self):
        with tempfile.TemporaryDirectory() as td:
            cfg, db, notifier, mon = self._make(td)
            # Transient network error without censorship keywords -> ignored
            self.assertFalse(mon.report_playback_blocked("123", "http://127.0.0.1:5244/d/test/a.mkv", "Connection timed out"))
            # 403 / 违规 -> alerted once, then deduplicated
            self.assertTrue(mon.report_playback_blocked("123", "http://127.0.0.1:5244/d/Movies/阿甘正传/a.mkv", "HTTP Error 403: 文件含违规内容"))
            self.assertEqual(len(notifier.sent), 1)
            self.assertFalse(mon.report_playback_blocked("123", "http://127.0.0.1:5244/d/Movies/阿甘正传/a.mkv", "HTTP Error 403: 文件含违规内容"))


if __name__ == "__main__":
    unittest.main()
