"""Unit tests for StateDB, MediaInfoWorker, DoubanEnricher, and IntroSkipper."""
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

from emby_enhancer.state_db import StateDB
from emby_enhancer.mediainfo_worker import canonical_strm_key
from emby_enhancer.douban_enricher import (
    parse_douban_ld_json,
    pick_best_suggest,
    patch_nfo_with_douban,
)
from emby_enhancer.intro_skipper import build_intro_chapters, merge_chapters_with_intro


class EnhancerModuleTests(unittest.TestCase):
    def test_state_db_roundtrip_and_summary(self):
        with tempfile.TemporaryDirectory() as td:
            db = StateDB(Path(td) / "enhancer.sqlite3")
            db.put_mediainfo(
                "/d/cloud-drive/movies/test.mkv",
                "Test Movie",
                "mkv",
                50 * 1024**3,
                7200 * 10_000_000,
                [{"Type": "Video", "Width": 3840, "Height": 2160}],
                "4K · REMUX",
            )
            mi = db.get_mediainfo("/d/cloud-drive/movies/test.mkv")
            self.assertIsNotNone(mi)
            self.assertEqual(mi["quality_tag"], "4K · REMUX")
            self.assertEqual(mi["streams"][0]["Height"], 2160)

            db.put_douban("Movie:27205:2010", status="ok", douban_id="3541415", title="盗梦空间", rating=9.4, summary="中文简介")
            self.assertEqual(db.get_douban("Movie:27205:2010")["rating"], 9.4)

            db.put_intro("item:100", status="ok", source="aniskip", intro_start=28.5, intro_end=118.5, credits_start=1260.0)
            self.assertEqual(db.get_intro("item:100")["source"], "aniskip")

            stats = db.summary_stats()
            self.assertEqual(stats["mediainfo_cached"], 1)
            self.assertEqual(stats["douban_matched"], 1)
            self.assertEqual(stats["intro_matched"], 1)

    def test_canonical_strm_key_strips_volatile_sign(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "a.strm"
            p.write_text("http://127.0.0.1:5244/d/%E7%A7%BB%E5%8A%A8/a.mkv?sign=abc123:0\n", encoding="utf-8")
            self.assertEqual(canonical_strm_key(str(p)), "/d/移动/a.mkv")

    def test_douban_ld_json_and_nfo_patch_preserves_tmdb(self):
        html = '''<html><script type="application/ld+json">
        {"name": "盗梦空间", "image": "https://img.doubanio.com/p.jpg",
         "description": "多姆·柯布是一名经验老道的窃贼。",
         "aggregateRating": {"ratingValue": "9.4"}}
        </script></html>'''
        parsed = parse_douban_ld_json(html)
        self.assertEqual(parsed["rating"], 9.4)
        self.assertIn("多姆", parsed["summary"])

        best = pick_best_suggest(
            [
                {"id": "111", "title": "盗梦空间", "year": "2010", "type": "movie"},
                {"id": "222", "title": "盗梦空间前传", "year": "2015", "type": "movie"},
            ],
            title="盗梦空间",
            year=2010,
            is_tv=False,
        )
        self.assertEqual(best["id"], "111")

        with tempfile.TemporaryDirectory() as td:
            nfo = Path(td) / "inception.nfo"
            nfo.write_text(
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<movie><title>盗梦空间</title><tmdbid>27205</tmdbid>'
                '<uniqueid type="tmdb" default="true">27205</uniqueid></movie>\n',
                encoding="utf-8",
            )
            changed = patch_nfo_with_douban(
                nfo, "movie", "盗梦空间", "3541415", 9.4, "中文简介测试", existing_overview=""
            )
            self.assertTrue(changed)
            root = ET.parse(str(nfo)).getroot()
            self.assertEqual(root.findtext("tmdbid"), "27205")
            self.assertEqual(root.findtext("tagline"), "豆瓣评分 9.4")
            self.assertEqual(root.findtext("rating"), "9.4")
            self.assertEqual(root.findtext("plot"), "中文简介测试")
            # Idempotent on second run
            changed2 = patch_nfo_with_douban(
                nfo, "movie", "盗梦空间", "3541415", 9.4, "中文简介测试", existing_overview="已有简介"
            )
            self.assertFalse(changed2)

    def test_intro_chapters_merge_and_reindex(self):
        rec = {"status": "ok", "intro_start": 30.0, "intro_end": 120.0, "credits_start": 1300.0}
        existing = [
            {"StartPositionTicks": 0, "Name": "Chapter 1", "MarkerType": "Chapter", "ChapterIndex": 0},
            {"StartPositionTicks": 600 * 10_000_000, "Name": "Chapter 2", "MarkerType": "Chapter", "ChapterIndex": 1},
        ]
        merged = merge_chapters_with_intro(existing, rec)
        types = [c["MarkerType"] for c in merged]
        self.assertEqual(types, ["Chapter", "IntroStart", "IntroEnd", "Chapter", "CreditsStart"])
        self.assertEqual([c["ChapterIndex"] for c in merged], [0, 1, 2, 3, 4])


if __name__ == "__main__":
    unittest.main()
