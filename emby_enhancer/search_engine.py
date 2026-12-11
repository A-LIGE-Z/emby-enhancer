"""High-speed in-memory Chinese / Pinyin / Traditional-Simplified / Fuzzy search engine.

Designed to run inside emby-302-proxy with zero Emby DB tokenizer changes.
Supports:
  - Simplified / Traditional Chinese conversion (zhconv)
  - Full pinyin & pinyin initials with polyphone support (pypinyin heteronym)
  - Punctuation-insensitive matching & ordered subsequence matching
  - Path/folder alias matching (e.g. searching "指环王3" finds "指环王：王者无敌")
  - TMDB / IMDB ID direct lookup (e.g. "tt0167260", "122", "tmdb:122")
"""
from dataclasses import dataclass, field
import itertools
import logging
import os
import re
import threading
import time

try:
    from pypinyin import Style, pinyin as _pypinyin
except ImportError:
    _pypinyin = None
    Style = None

try:
    import zhconv as _zhconv
except ImportError:
    _zhconv = None

LOG = logging.getLogger("emby-enhancer.search")

RE_PUNCT = re.compile(r"[\s·•:：\-—_（）()【】\[\],，.。!！?？'\"‘’“”/\\+~～]+")
RE_CJK = re.compile(r"[\u4e00-\u9fff]")
RE_ASCII_ALNUM = re.compile(r"^[a-z0-9\s]+$")
RE_IMDB = re.compile(r"^tt\d{6,9}$", re.I)

ROMAN_MAP = {
    "Ⅰ": "1", "Ⅱ": "2", "Ⅲ": "3", "Ⅳ": "4", "Ⅴ": "5",
    "Ⅵ": "6", "Ⅶ": "7", "Ⅷ": "8", "Ⅸ": "9", "Ⅹ": "10",
}
CN_NUM_TAIL = {"一": "1", "二": "2", "三": "3", "四": "4", "五": "5", "六": "6", "七": "7", "八": "8", "九": "9"}


def to_simplified(text: str) -> str:
    if not text:
        return ""
    if _zhconv is not None:
        return _zhconv.convert(text, "zh-hans")
    return text


def normalize_text(text: str) -> str:
    if not text:
        return ""
    s = to_simplified(text).lower()
    for r, d in ROMAN_MAP.items():
        s = s.replace(r.lower(), d)
    s = RE_PUNCT.sub("", s)
    return s


def extract_pinyin_variants(text: str, max_variants: int = 16) -> tuple[list[str], list[str]]:
    """Return (full_pinyin_variants, initial_variants) handling polyphones safely."""
    if not text or _pypinyin is None:
        return [], []
    s = normalize_text(text)
    if not s or not RE_CJK.search(s):
        return [], []
    # Use heteronym on short titles (<= 14 chars) to cover polyphones like 重庆/长津湖/行
    use_heteronym = len(s) <= 14
    raw = _pypinyin(s, style=Style.NORMAL, heteronym=use_heteronym, errors="default")
    # Limit branching factor per character to 2 to avoid combinatorial blowup
    choices_full = []
    choices_init = []
    for item in raw:
        dedup = []
        for cand in item:
            c = RE_PUNCT.sub("", cand.lower())
            if c and c not in dedup:
                dedup.append(c)
            if len(dedup) >= 2:
                break
        if not dedup:
            continue
        choices_full.append(dedup)
        inits = []
        for c in dedup:
            ch = c[0] if c[0].isalpha() else c
            if ch not in inits:
                inits.append(ch)
        choices_init.append(inits)

    full_vars = []
    for combo in itertools.islice(itertools.product(*choices_full), max_variants):
        full_vars.append("".join(combo))
    init_vars = []
    for combo in itertools.islice(itertools.product(*choices_init), max_variants):
        v = "".join(combo)
        if v not in init_vars:
            init_vars.append(v)
    return full_vars, init_vars


def extract_path_aliases(path: str) -> list[str]:
    """Extract clean parent/filename aliases so folder names like '指环王3' remain searchable."""
    if not path:
        return []
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    aliases = []
    for part in parts[-2:]:
        # Skip generic library category names
        if part in (
            "library_movies", "library_series", "mobile", "openlist", "emby", "srv",
            "电影", "电视剧", "动画电影", "纪录电影", "华语电影", "外语电影", "亚洲电影",
            "国产剧", "欧美剧", "亚洲剧", "国漫", "日漫", "美漫", "儿童", "纪录片", "综艺", "未分类",
        ):
            continue
        base = re.sub(r"\.(?:strm|mkv|mp4|ts|m2ts|avi)$", "", part, flags=re.I)
        if base:
            aliases.append(base)
    return aliases


@dataclass
class IndexedItem:
    item_id: str
    item_type: str
    name: str
    norm_name: str
    norm_orig: str
    aliases: list[str] = field(default_factory=list)
    pinyin_full: list[str] = field(default_factory=list)
    pinyin_init: list[str] = field(default_factory=list)
    provider_ids: dict = field(default_factory=dict)
    year: int | None = None


def _is_subsequence(needle: str, haystack: str) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    it = iter(haystack)
    return all(ch in it for ch in needle)


class SearchEngine:
    def __init__(self):
        self._lock = threading.RLock()
        self._items: list[IndexedItem] = []
        self._last_refresh: float = 0.0
        self._refresh_count: int = 0

    def build_index(self, raw_items: list[dict]) -> int:
        indexed: list[IndexedItem] = []
        for it in raw_items:
            iid = str(it.get("Id") or "")
            itype = str(it.get("Type") or "")
            name = str(it.get("Name") or "")
            if not iid or not name:
                continue
            orig = str(it.get("OriginalTitle") or "")
            sort_name = str(it.get("SortName") or "")
            path = str(it.get("Path") or "")
            norm_name = normalize_text(name)
            norm_orig = normalize_text(orig)

            aliases = []
            for raw_a in [sort_name, *extract_path_aliases(path)]:
                na = normalize_text(raw_a)
                if na and na != norm_name and na != norm_orig and na not in aliases:
                    aliases.append(na)

            py_full, py_init = extract_pinyin_variants(name)
            # Also index pinyin of short path alias if distinct (e.g. 指环王3)
            for raw_a in extract_path_aliases(path):
                if len(normalize_text(raw_a)) <= 16 and RE_CJK.search(raw_a):
                    af, ai = extract_pinyin_variants(raw_a, max_variants=4)
                    for x in af:
                        if x not in py_full:
                            py_full.append(x)
                    for x in ai:
                        if x not in py_init:
                            py_init.append(x)

            pids = {
                k.lower(): str(v).lower()
                for k, v in (it.get("ProviderIds") or {}).items()
                if v
            }
            year = it.get("ProductionYear")
            indexed.append(
                IndexedItem(
                    item_id=iid,
                    item_type=itype,
                    name=name,
                    norm_name=norm_name,
                    norm_orig=norm_orig,
                    aliases=aliases,
                    pinyin_full=py_full,
                    pinyin_init=py_init,
                    provider_ids=pids,
                    year=year if isinstance(year, int) else None,
                )
            )
        with self._lock:
            self._items = indexed
            self._last_refresh = time.time()
            self._refresh_count += 1
        return len(indexed)

    def stats(self) -> dict:
        with self._lock:
            return {
                "indexed_items": len(self._items),
                "last_refresh": self._last_refresh,
                "refresh_count": self._refresh_count,
                "has_pypinyin": _pypinyin is not None,
                "has_zhconv": _zhconv is not None,
            }

    def score_item(self, item: IndexedItem, q_raw: str, q_norm: str, q_tokens: list[str], q_ascii: bool) -> float:
        # 1. Direct ProviderId match (tt..., tmdb:123, imdb:tt...)
        q_low = q_raw.strip().lower()
        if RE_IMDB.match(q_low) and item.provider_ids.get("imdb") == q_low:
            return 100.0
        if q_low.startswith("tmdb:") and item.provider_ids.get("tmdb") == q_low[5:].strip():
            return 100.0
        if q_low.startswith("imdb:") and item.provider_ids.get("imdb") == q_low[5:].strip():
            return 100.0

        best = 0.0

        # 2. Normalized title match (handles Simplified/Traditional & punctuation)
        if q_norm == item.norm_name:
            best = max(best, 100.0)
        elif item.norm_name.startswith(q_norm):
            best = max(best, 92.0)
        elif q_norm in item.norm_name:
            best = max(best, 84.0)

        # 3. Original title match
        if item.norm_orig:
            if q_norm == item.norm_orig:
                best = max(best, 96.0)
            elif item.norm_orig.startswith(q_norm):
                best = max(best, 88.0)
            elif q_norm in item.norm_orig:
                best = max(best, 78.0)

        # 4. Path/SortName alias match (e.g. "指环王3" in folder/filename)
        for alias in item.aliases:
            if q_norm == alias:
                best = max(best, 90.0)
            elif alias.startswith(q_norm):
                best = max(best, 80.0)
            elif q_norm in alias:
                best = max(best, 74.0)

        # 5. Pinyin full & initials matching (when query is ASCII/alphanumeric)
        if q_ascii and len(q_norm) >= 2:
            for pf in item.pinyin_full:
                if pf == q_norm:
                    best = max(best, 86.0)
                elif pf.startswith(q_norm):
                    best = max(best, 76.0)
                elif len(q_norm) >= 3 and q_norm in pf:
                    best = max(best, 66.0)
            for pi in item.pinyin_init:
                if pi == q_norm:
                    best = max(best, 82.0)
                elif pi.startswith(q_norm):
                    best = max(best, 72.0)
                elif len(q_norm) >= 2 and q_norm in pi:
                    best = max(best, 62.0)

        # 6. Multi-token match (e.g. "指环王 无敌" or "银河 3")
        if best < 60.0 and len(q_tokens) >= 2:
            haystack = " ".join([item.norm_name, item.norm_orig, *item.aliases, *item.pinyin_full[:2]])
            if all(tok in haystack for tok in q_tokens):
                best = max(best, 64.0)

        # 7. Ordered character subsequence for CJK queries >= 2 chars (e.g. "指环无敌")
        if best < 55.0 and not q_ascii and len(q_norm) >= 2:
            if _is_subsequence(q_norm, item.norm_name):
                best = max(best, 56.0)
            elif any(_is_subsequence(q_norm, a) for a in item.aliases):
                best = max(best, 52.0)

        # Slight length tie-breaker so exact/shorter titles rank higher
        if best > 0:
            best -= min(len(item.norm_name), 60) * 0.01
        return best

    def search(
        self,
        query: str,
        include_types: set[str] | None = None,
        limit: int = 50,
    ) -> list[tuple[IndexedItem, float]]:
        q_raw = (query or "").strip()
        if not q_raw:
            return []
        q_norm = normalize_text(q_raw)
        if not q_norm:
            return []
        q_tokens = [normalize_text(t) for t in re.split(r"\s+", q_raw) if normalize_text(t)]
        q_ascii = bool(RE_ASCII_ALNUM.match(q_norm))

        with self._lock:
            snapshot = list(self._items)

        scored = []
        for item in snapshot:
            if include_types and item.item_type not in include_types:
                continue
            sc = self.score_item(item, q_raw, q_norm, q_tokens, q_ascii)
            if sc > 0:
                scored.append((item, sc))

        scored.sort(key=lambda x: (-x[1], x[0].name))
        return scored[:limit]
