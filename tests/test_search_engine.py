"""Unit tests for Chinese/Pinyin/Traditional/Fuzzy SearchEngine and MultiVersion."""
import unittest
from emby_enhancer.search_engine import SearchEngine, normalize_text, extract_pinyin_variants
from emby_enhancer.multiversion import beautify_media_sources, describe_media_source


SAMPLE_ITEMS = [
    {
        "Id": "19479",
        "Type": "Movie",
        "Name": "指环王：王者无敌",
        "OriginalTitle": "The Lord of the Rings: The Return of the King",
        "Path": "/srv/emby/openlist/library_movies/外语电影/指环王3/LOTR3.2003.2160p.strm",
        "ProviderIds": {"Tmdb": "122", "Imdb": "tt0167260"},
        "ProductionYear": 2003,
    },
    {
        "Id": "550",
        "Type": "Movie",
        "Name": "搏击俱乐部",
        "OriginalTitle": "Fight Club",
        "Path": "/srv/emby/openlist/library_movies/外语电影/搏击俱乐部/Fight.Club.1999.strm",
        "ProviderIds": {"Tmdb": "550", "Imdb": "tt0137523"},
        "ProductionYear": 1999,
    },
    {
        "Id": "1001",
        "Type": "Series",
        "Name": "重庆森林",
        "OriginalTitle": "Chungking Express",
        "Path": "/srv/emby/openlist/library_movies/华语电影/重庆森林/ck.strm",
        "ProviderIds": {"Tmdb": "11104"},
        "ProductionYear": 1994,
    },
    {
        "Id": "1002",
        "Type": "Series",
        "Name": "毒液：最后一舞",
        "OriginalTitle": "Venom: The Last Dance",
        "Path": "/srv/emby/openlist/library_movies/外语电影/毒液3/Venom.2024.strm",
        "ProviderIds": {"Tmdb": "912649"},
        "ProductionYear": 2024,
    },
]


class SearchEngineTests(unittest.TestCase):
    def setUp(self):
        self.engine = SearchEngine()
        self.engine.build_index(SAMPLE_ITEMS)

    def _top_id(self, query, include_types=None):
        res = self.engine.search(query, include_types=include_types)
        return res[0][0].item_id if res else None

    def test_chinese_exact_and_substring(self):
        self.assertEqual(self._top_id("指环王"), "19479")
        self.assertEqual(self._top_id("王者无敌"), "19479")
        self.assertEqual(self._top_id("搏击"), "550")

    def test_folder_alias_search(self):
        # Searching "指环王3" finds "指环王：王者无敌" via folder alias
        self.assertEqual(self._top_id("指环王3"), "19479")
        self.assertEqual(self._top_id("毒液3"), "1002")

    def test_original_english_and_provider_ids(self):
        self.assertEqual(self._top_id("Fight Club"), "550")
        self.assertEqual(self._top_id("tt0137523"), "550")
        self.assertEqual(self._top_id("tmdb:122"), "19479")

    def test_subsequence_and_tokens(self):
        self.assertEqual(self._top_id("指环 无敌"), "19479")
        self.assertEqual(self._top_id("指环无敌"), "19479")

    def test_type_filtering(self):
        self.assertIsNone(self._top_id("搏击", include_types={"Series"}))
        self.assertEqual(self._top_id("搏击", include_types={"Movie"}), "550")

    def test_pinyin_and_traditional_when_installed(self):
        stats = self.engine.stats()
        if stats["has_pypinyin"]:
            self.assertEqual(self._top_id("zhihuanwang"), "19479")
            self.assertEqual(self._top_id("zhw"), "19479")
            self.assertEqual(self._top_id("bjjlb"), "550")
            # Polyphone check: 重庆 -> chongqing / cq
            self.assertEqual(self._top_id("cqsl"), "1001")
        if stats["has_zhconv"]:
            self.assertEqual(self._top_id("指環王：王者無敵"), "19479")
            self.assertEqual(self._top_id("搏擊俱樂部"), "550")


class MultiVersionTests(unittest.TestCase):
    def test_sorting_and_beautification(self):
        sources = [
            {
                "Id": "ms_1080",
                "Name": "movie.1080p.webdl",
                "Path": "/lib/movie.1080p.WEB-DL.AAC.strm",
                "Size": 4 * 1024**3,
                "Bitrate": 8_000_000,
                "MediaStreams": [
                    {"Type": "Video", "Width": 1920, "Height": 1080},
                    {"Type": "Audio", "Codec": "aac"},
                ],
            },
            {
                "Id": "ms_4k",
                "Name": "movie.2160p.remux",
                "Path": "/lib/movie.2160p.UHD.BluRay.REMUX.DV.HDR.TrueHD.Atmos.strm",
                "Size": 60 * 1024**3,
                "Bitrate": 75_000_000,
                "MediaStreams": [
                    {"Type": "Video", "Width": 3840, "Height": 2160, "VideoRange": "Dolby Vision"},
                    {"Type": "Audio", "Codec": "truehd", "Profile": "Dolby TrueHD + Dolby Atmos"},
                ],
            },
        ]
        out = beautify_media_sources(sources)
        self.assertEqual(out[0]["Id"], "ms_4k")
        self.assertIn("4K", out[0]["Name"])
        self.assertIn("杜比视界", out[0]["Name"])
        self.assertIn("TrueHD Atmos", out[0]["Name"])
        self.assertIn("60.0GB", out[0]["Name"])
        self.assertEqual(out[1]["Id"], "ms_1080")


if __name__ == "__main__":
    unittest.main()
