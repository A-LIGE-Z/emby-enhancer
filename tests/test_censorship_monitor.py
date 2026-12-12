"""Comprehensive unit tests for v1.2.0 OpenList probe, dual-tier scheduling, load guard, and double-confirm."""
from datetime import datetime
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from emby_enhancer.censorship_monitor import (
    CensorshipMonitor,
    in_blackout_window,
    is_size_collapsed,
    parse_cpuset_count,
)
from emby_enhancer.config import EnhancerConfig
from emby_enhancer.openlist_client import validate_video_magic, is_video_path
from emby_enhancer.state_db import StateDB


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def send(self, title, message, level="warning"):
        self.sent.append((title, message, level))
        return {"fake": {"ok": True}}


class FakeOpenList:
    configured = True

    def __init__(self, probes=None, dirs=None):
        self.probes = probes or {}
        self.dirs = dirs or {}
        self.probe_calls = []

    def list_dir(self, path, refresh=False):
        return list(self.dirs.get(path, []))

    def probe_file_512b(self, cloud_path, refresh_parent=False):
        self.probe_calls.append((cloud_path, refresh_parent))
        val = self.probes.get(cloud_path)
        if callable(val):
            return val(cloud_path, refresh_parent)
        return val or {"ok": True, "kind": "ok", "http_status": 206, "real_size": 4_000_000_000, "content_type": "video/x-matroska", "magic": "ebml", "detail": "ok"}


class OpenListMagicAndGuardTests(unittest.TestCase):
    def test_video_magic_validation(self):
        self.assertTrue(is_video_path("/a/movie.MKV"))
        self.assertFalse(is_video_path("/a/photo.jpg"))

        ok_mkv, tag = validate_video_magic("a.mkv", b"\x1a\x45\xdf\xa3" + b"\x00" * 64)
        self.assertTrue(ok_mkv)
        self.assertEqual(tag, "ebml")

        ok_mp4, tag = validate_video_magic("a.mp4", b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32)
        self.assertTrue(ok_mp4)
        self.assertEqual(tag, "isobmff")

        ok_ts, tag = validate_video_magic("a.ts", b"\x47\x40\x00\x10" + b"\x00" * 184)
        self.assertTrue(ok_ts)

        # Disguised HTML or JSON block page must fail
        bad_html, reason = validate_video_magic("a.mkv", b"<!DOCTYPE html><html><body>Forbidden</body></html>")
        self.assertFalse(bad_html)
        self.assertIn("拦截", reason)

        bad_json, _ = validate_video_magic("a.mp4", b'{"code":403,"message":"blocked"}')
        self.assertFalse(bad_json)

        bad_corrupt, _ = validate_video_magic("a.mkv", b"NOT_AN_MKV_HEADER_BYTES")
        self.assertFalse(bad_corrupt)

    def test_blackout_window(self):
        self.assertTrue(in_blackout_window("02:50", "04:10", datetime(2026, 12, 12, 3, 15)))
        self.assertFalse(in_blackout_window("02:50", "04:10", datetime(2026, 12, 12, 4, 15)))
        self.assertFalse(in_blackout_window("02:50", "04:10", datetime(2026, 12, 12, 23, 0)))
        # Overnight wrap
        self.assertTrue(in_blackout_window("23:30", "01:00", datetime(2026, 12, 12, 0, 20)))


class CensorshipMonitorTests(unittest.TestCase):
    def _make(self, td: str, openlist=None, reverify_sec: int = 0, ignore_missing=None):
        cfg = EnhancerConfig(
            state_dir=td,
            strm_sync_state_path=str(Path(td) / "strm_state.json"),
            censorship_cooldown_seconds=86400,
            censorship_reverify_seconds=reverify_sec,
            censorship_daily_mounts=["/drive1"],
            censorship_other_mounts=["/drive2", "/quark"],
            censorship_ignore_missing_prefixes=ignore_missing or ["/quark/movies"],
            censorship_blackout_start="02:50",
            censorship_blackout_end="04:10",
        )
        db = StateDB(cfg.db_path)
        notifier = FakeNotifier()
        mon = CensorshipMonitor(cfg, db, notifier, openlist=openlist)
        return cfg, db, notifier, mon

    def _write_state(self, path: str, files: dict):
        Path(path).write_text(json.dumps({"files": files}, ensure_ascii=False), encoding="utf-8")

    def test_size_collapse_detector(self):
        self.assertTrue(is_size_collapsed(4 * 1024**3, int(1.5 * 1024**2)))
        self.assertTrue(is_size_collapsed(4 * 1024**3, 0))
        self.assertFalse(is_size_collapsed(50 * 1024**2, 10 * 1024**2))
        self.assertFalse(is_size_collapsed(4 * 1024**3, int(3.8 * 1024**3)))

    def test_soft_and_hard_censorship_with_dedup_and_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            cfg, db, notifier, mon = self._make(td, openlist=None, reverify_sec=0)
            files = {
                "/drive1/movies/权力的游戏/S01E01.mkv": {"size": 4_500_000_000, "target": "权力的游戏/S01E01.mkv.strm"},
                "/drive1/movies/权力的游戏/S01E02.mkv": {"size": 4_200_000_000, "target": "权力的游戏/S01E02.mkv.strm"},
                "/drive1/movies/盗梦空间/Inception.mkv": {"size": 50_000_000_000, "target": "盗梦空间/Inception.mkv.strm"},
            }
            self._write_state(cfg.strm_sync_state_path, files)
            r1 = mon.run_strm_l1_sync()
            self.assertEqual(r1["initialized"], 3)
            self.assertEqual(len(notifier.sent), 0)

            files2 = {
                "/drive1/movies/权力的游戏/S01E01.mkv": {"size": 1_200_000, "target": "权力的游戏/S01E01.mkv.strm"},
                "/drive1/movies/盗梦空间/Inception.mkv": {"size": 50_000_000_000, "target": "盗梦空间/Inception.mkv.strm"},
            }
            self._write_state(cfg.strm_sync_state_path, files2)
            r2 = mon.run_strm_l1_sync()
            self.assertEqual(r2["new_alerts"], 2)
            self.assertEqual(len(notifier.sent), 1)
            self.assertIn("权力的游戏", notifier.sent[0][1])
            self.assertIn("共 2 个文件异常", notifier.sent[0][1])

            r3 = mon.run_strm_l1_sync()
            self.assertEqual(r3["new_alerts"], 0)
            self.assertEqual(len(notifier.sent), 1)

            files3 = {
                "/drive1/movies/权力的游戏/S01E01.mkv": {"size": 4_500_000_000, "target": "权力的游戏/S01E01.mkv.strm"},
                "/drive1/movies/盗梦空间/Inception.mkv": {"size": 50_000_000_000, "target": "盗梦空间/Inception.mkv.strm"},
            }
            self._write_state(cfg.strm_sync_state_path, files3)
            r4 = mon.run_strm_l1_sync()
            self.assertEqual(r4["recovered"], 1)

    def test_15min_double_confirm_filters_transient_and_confirms_real_censorship(self):
        with tempfile.TemporaryDirectory() as td:
            # First file returns 403 once then recovers (glitch -> NO alert).
            # Second file returns 8s warning video size on BOTH probes (real -> 1 alert).
            calls = {"f1": 0}
            def probe_f1(_cp, refresh):
                calls["f1"] += 1
                if calls["f1"] == 1:
                    return {"ok": False, "kind": "blocked", "http_status": 403, "real_size": None, "content_type": "", "magic": "", "detail": "HTTP 403"}
                return {"ok": True, "kind": "ok", "http_status": 206, "real_size": 4_000_000_000, "content_type": "video/x-matroska", "magic": "ebml", "detail": "ok"}

            fake_ol = FakeOpenList(probes={
                "/drive1/movies/ShowA/ep1.mkv": probe_f1,
                "/drive1/movies/ShowB/ep1.mkv": {"ok": True, "kind": "ok", "http_status": 206, "real_size": 1_800_000, "content_type": "video/mp4", "magic": "isobmff", "detail": "ok"},
            })
            cfg, db, notifier, mon = self._make(td, openlist=fake_ol, reverify_sec=900)
            now = time.time()
            db.upsert_file_baselines_bulk([
                ("/drive1/movies/ShowA/ep1.mkv", "ShowA", 4_000_000_000, 4_000_000_000, now, "ok", "/drive1", "daily"),
                ("/drive1/movies/ShowB/ep1.mkv", "ShowB", 5_000_000_000, 5_000_000_000, now, "ok", "/drive1", "daily"),
            ])

            with patch.object(mon, "can_run_heavy_work", return_value=(True, "")):
                # Step 1 & 2: both detected and queued as pending_verify, ZERO alerts sent yet!
                r1 = mon.run_deep_step()
                self.assertEqual(r1["result"], "pending_reverify")
                mon._last_deep_at["daily"] = 0
                r2 = mon.run_deep_step()
                self.assertEqual(r2["result"], "pending_reverify")
                self.assertEqual(len(notifier.sent), 0)

                # Backdate pending_since by 16 minutes to simulate 15-min wait elapsed
                db.set_file_pending("/drive1/movies/ShowA/ep1.mkv", "blocked", "HTTP 403", now - 960)
                db.set_file_pending("/drive1/movies/ShowB/ep1.mkv", "size_collapsed", "5GB -> 1.8MB", now - 960)

                rev = mon.run_pending_reverify(limit=5)
                self.assertEqual(rev["due"], 2)
                self.assertEqual(rev["cleared"], 1)     # ShowA recovered -> filtered!
                self.assertEqual(rev["confirmed"], 1)   # ShowB confirmed -> alerted!
                self.assertEqual(len(notifier.sent), 1)
                self.assertIn("ShowB", notifier.sent[0][1])
                self.assertNotIn("ShowA", notifier.sent[0][1])

    def test_load_guard_yields_under_high_load_and_low_mem(self):
        self.assertEqual(parse_cpuset_count("0-1"), 2)
        self.assertEqual(parse_cpuset_count("0,2-3,5"), 4)
        with tempfile.TemporaryDirectory() as td:
            _, _, _, mon = self._make(td, openlist=FakeOpenList())
            # 1. Container cgroup CPU >= 70% -> yields even if memory is ample
            with patch("emby_enhancer.censorship_monitor.in_blackout_window", return_value=False), \
                 patch.object(mon, "read_container_cpu_pct", return_value=78.5), \
                 patch("emby_enhancer.censorship_monitor.read_avail_memory_mb", return_value=1400.0):
                ok, why = mon.can_run_heavy_work()
                self.assertFalse(ok)
                self.assertIn("high_cpu", why)

            # 2. Container cgroup CPU < 70% -> passes EVEN WHEN shared host loadavg is 3.9!
            with patch("emby_enhancer.censorship_monitor.in_blackout_window", return_value=False), \
                 patch.object(mon, "read_container_cpu_pct", return_value=22.5), \
                 patch("emby_enhancer.censorship_monitor.read_system_load1", return_value=3.9), \
                 patch("emby_enhancer.censorship_monitor.read_avail_memory_mb", return_value=1400.0):
                ok, why = mon.can_run_heavy_work()
                self.assertTrue(ok)
                self.assertEqual(why, "")
                snap = mon.guard_snapshot()
                self.assertEqual(snap["container_cpu_pct"], 22.5)
                self.assertEqual(snap["avail_mem_mb"], 1400.0)

            # 3. Bare-metal fallback (cgroup unavailable -> None): load1 >= 1.5 yields
            with patch("emby_enhancer.censorship_monitor.in_blackout_window", return_value=False), \
                 patch.object(mon, "read_container_cpu_pct", return_value=None), \
                 patch("emby_enhancer.censorship_monitor.read_system_load1", return_value=2.1), \
                 patch("emby_enhancer.censorship_monitor.read_avail_memory_mb", return_value=1200.0):
                ok, why = mon.can_run_heavy_work()
                self.assertFalse(ok)
                self.assertIn("high_load1", why)

            # 4. Low available memory yields
            with patch("emby_enhancer.censorship_monitor.in_blackout_window", return_value=False), \
                 patch.object(mon, "read_container_cpu_pct", return_value=18.0), \
                 patch("emby_enhancer.censorship_monitor.read_avail_memory_mb", return_value=300.0):
                ok, why = mon.can_run_heavy_work()
                self.assertFalse(ok)
                self.assertIn("low_mem", why)

    def test_ignore_missing_on_quark_transfer_folder_but_catch_soft_censorship(self):
        with tempfile.TemporaryDirectory() as td:
            fake_ol = FakeOpenList()
            cfg, db, notifier, mon = self._make(td, openlist=fake_ol, reverify_sec=0, ignore_missing=["/quark/movies"])
            now = time.time()
            # Bootstrap 2 files under /quark/movies
            mon._ingest_snapshot("/quark", "/quark", "cycle4d", {
                "/quark/movies/FilmA/a.mkv": {"size": 4_000_000_000},
                "/quark/movies/FilmB/b.mkv": {"size": 4_000_000_000},
            }, now, immediate_alert_without_reverify=True)
            # FilmA deleted by user -> ignored; FilmB shrunk to 1.5MB -> ALERTED!
            r = mon._ingest_snapshot("/quark", "/quark", "cycle4d", {
                "/quark/movies/FilmB/b.mkv": {"size": 1_500_000},
            }, now + 10, immediate_alert_without_reverify=True)
            self.assertEqual(r["new_alerts"], 1)
            self.assertEqual(len(notifier.sent), 1)
            self.assertIn("FilmB", notifier.sent[0][1])
            self.assertNotIn("FilmA", notifier.sent[0][1])

    def test_bulk_outage_guard_prevents_false_censorship_flood(self):
        with tempfile.TemporaryDirectory() as td:
            cfg, db, notifier, mon = self._make(td, openlist=None, reverify_sec=0)
            files = {f"/drive1/movies/Show{i}/ep1.mkv": {"size": 2_000_000_000, "target": f"Show{i}/ep1.mkv.strm"} for i in range(60)}
            self._write_state(cfg.strm_sync_state_path, files)
            mon.run_strm_l1_sync()

            half = dict(list(files.items())[:30])
            self._write_state(cfg.strm_sync_state_path, half)
            r = mon.run_strm_l1_sync()
            self.assertTrue(r.get("bulk_outage"))
            self.assertEqual(len(notifier.sent), 1)
            self.assertIn("网盘连接异常", notifier.sent[0][0])

    def test_realtime_playback_blocked_alert_and_cooldown(self):
        with tempfile.TemporaryDirectory() as td:
            cfg, db, notifier, mon = self._make(td)
            self.assertFalse(mon.report_playback_blocked("123", "http://127.0.0.1:5244/d/test/a.mkv", "Connection timed out"))
            self.assertTrue(mon.report_playback_blocked("123", "http://127.0.0.1:5244/d/Movies/阿甘正传/a.mkv", "HTTP Error 403: 文件含违规内容"))
            self.assertEqual(len(notifier.sent), 1)
            self.assertFalse(mon.report_playback_blocked("123", "http://127.0.0.1:5244/d/Movies/阿甘正传/a.mkv", "HTTP Error 403: 文件含违规内容"))

    def test_dynamic_interval_math(self):
        with tempfile.TemporaryDirectory() as td:
            _, _, _, mon = self._make(td)
            stats = {
                "daily": {"total": 5734, "checked_in_window": 0},
                "cycle4d": {"total": 4000, "checked_in_window": 0},
            }
            iv_daily = mon.dynamic_interval_for_tier("daily", stats)
            iv_other = mon.dynamic_interval_for_tier("cycle4d", stats)
            # 20h / 5734 ~= 12.56s
            self.assertAlmostEqual(iv_daily, 12.55, delta=0.2)
            # 84h / 4000 ~= 75.6s
            self.assertAlmostEqual(iv_other, 75.6, delta=0.5)


if __name__ == "__main__":
    unittest.main()
