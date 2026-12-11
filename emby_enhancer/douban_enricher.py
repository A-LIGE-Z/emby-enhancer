"""Rate-limited Douban auxiliary scraper (Chinese synopsis, Douban rating, missing poster).

Strictly non-destructive:
  - Preserves existing TMDB IDs and valid Chinese plots.
  - Writes Douban rating to NFO (<tagline> / <rating>) and <uniqueid type="douban">.
  - Downloads poster.jpg only when Emby item has no Primary poster.
  - Permanent cache + 14-day negative cache in StateDB to avoid rate limits.
"""
try:
    import grp
except ImportError:
    grp = None
import json
import logging
import os
from pathlib import Path
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from .config import EnhancerConfig
from .emby_client import EmbyClient
from .search_engine import normalize_text, to_simplified
from .state_db import StateDB

LOG = logging.getLogger("emby-enhancer.douban")

RE_CJK = re.compile(r"[\u4e00-\u9fff]")
RE_JSON_LD = re.compile(r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>', re.S | re.I)
NEGATIVE_TTL_SEC = 14 * 86400

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def parse_douban_ld_json(html: str) -> dict:
    """Extract rating, description, poster image from Douban subject HTML JSON-LD."""
    m = RE_JSON_LD.search(html or "")
    if not m:
        return {}
    raw = re.sub(r"[\x00-\x1f]", " ", m.group(1)).strip()
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    agg = data.get("aggregateRating") or {}
    rating = None
    try:
        val = float(agg.get("ratingValue"))
        if 0 < val <= 10:
            rating = round(val, 1)
    except (TypeError, ValueError):
        pass
    return {
        "title": str(data.get("name") or "").strip(),
        "rating": rating,
        "summary": str(data.get("description") or "").strip(),
        "poster_url": str(data.get("image") or "").strip(),
    }


def pick_best_suggest(candidates: list[dict], title: str, year: int | None, is_tv: bool) -> dict | None:
    if not isinstance(candidates, list) or not candidates:
        return None
    norm_q = normalize_text(title)
    best = None
    best_score = -1
    for c in candidates:
        ctype = str(c.get("type") or "").lower()
        if ctype not in ("movie", "tv", ""):
            continue
        ctitle = str(c.get("title") or "")
        sub = str(c.get("sub_title") or "")
        norm_t = normalize_text(ctitle)
        norm_sub = normalize_text(sub)
        score = 0
        if norm_t == norm_q or norm_sub == norm_q:
            score += 50
        elif norm_q and (norm_q in norm_t or norm_t in norm_q):
            score += 30
        else:
            continue
        cyear = None
        try:
            cyear = int(str(c.get("year") or "")[:4])
        except ValueError:
            pass
        if year and cyear:
            diff = abs(year - cyear)
            if diff == 0:
                score += 35
            elif diff == 1:
                score += 20
            elif diff > 3:
                score -= 25
        # Douban suggest sets episode field for TV shows
        has_ep = bool(c.get("episode"))
        if is_tv and has_ep:
            score += 10
        elif not is_tv and not has_ep:
            score += 10
        if score > best_score:
            best_score = score
            best = c
    return best if best_score >= 30 else None


def patch_nfo_with_douban(
    nfo_path: Path,
    root_tag: str,
    title: str,
    douban_id: str,
    rating: float | None,
    summary: str,
    existing_overview: str,
    write_rating_tagline: bool = True,
) -> bool:
    """Safely enrich an NFO file with Douban metadata without losing TMDB IDs or Chinese plots."""
    if nfo_path.exists():
        try:
            tree = ET.parse(str(nfo_path))
            root = tree.getroot()
        except Exception:
            root = ET.Element(root_tag)
            ET.SubElement(root, "title").text = title
    else:
        root = ET.Element(root_tag)
        ET.SubElement(root, "title").text = title

    changed = False

    # 1. Add <uniqueid type="douban"> if absent
    if douban_id:
        has_db_uid = any(
            (el.attrib.get("type") or "").lower() == "douban"
            for el in root.findall("uniqueid")
        )
        if not has_db_uid:
            el = ET.SubElement(root, "uniqueid", {"type": "douban"})
            el.text = str(douban_id)
            changed = True

    # 2. Write Douban rating into <tagline> (visible across Yamby/Infuse/Web) and <rating> if empty
    if rating is not None:
        if write_rating_tagline:
            tl = root.find("tagline")
            tag_val = f"豆瓣评分 {rating:.1f}"
            if tl is None:
                tl = ET.SubElement(root, "tagline")
                tl.text = tag_val
                changed = True
            elif not (tl.text or "").strip() or (tl.text or "").strip().startswith("豆瓣评分"):
                if (tl.text or "").strip() != tag_val:
                    tl.text = tag_val
                    changed = True
        rt = root.find("rating")
        if rt is None or not (rt.text or "").strip():
            if rt is None:
                rt = ET.SubElement(root, "rating")
            rt.text = f"{rating:.1f}"
            changed = True

    # 3. Backfill Chinese summary only if both Emby Overview and NFO <plot> lack Chinese
    nfo_plot_el = root.find("plot")
    nfo_plot = (nfo_plot_el.text or "").strip() if nfo_plot_el is not None else ""
    if summary and RE_CJK.search(summary):
        if not RE_CJK.search(existing_overview or "") and not RE_CJK.search(nfo_plot):
            if nfo_plot_el is None:
                nfo_plot_el = ET.SubElement(root, "plot")
            nfo_plot_el.text = summary
            changed = True

    if changed:
        xml_bytes = ET.tostring(root, encoding="utf-8", xml_declaration=True)
        tmp = nfo_path.with_suffix(nfo_path.suffix + ".tmp")
        tmp.write_bytes(xml_bytes + b"\n")
        try:
            os.chmod(tmp, 0o640)
            if grp is not None:
                gid = grp.getgrnam("emby").gr_gid
                os.chown(tmp, 0, gid)
        except (OSError, KeyError, AttributeError):
            pass
        os.replace(tmp, nfo_path)
    return changed


class DoubanEnricher:
    def __init__(self, cfg: EnhancerConfig, db: StateDB, client: EmbyClient):
        self.cfg = cfg
        self.db = db
        self.client = client
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def lookup_douban(self, title: str, year: int | None, is_tv: bool) -> dict | None:
        q = to_simplified(title).strip()
        if not q:
            return None
        url = "https://movie.douban.com/j/subject_suggest?" + urllib.parse.urlencode({"q": q})
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": "https://movie.douban.com/"})
        try:
            with self._opener.open(req, timeout=12) as resp:
                cands = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:
            LOG.warning("Douban suggest failed for %s: %s", q, type(exc).__name__)
            return None

        best = pick_best_suggest(cands, q, year, is_tv)
        if not best or not best.get("id"):
            return None

        sid = str(best["id"])
        poster = str(best.get("img") or "").strip()
        detail = {"douban_id": sid, "title": str(best.get("title") or q), "rating": None, "summary": "", "poster_url": poster}

        # Fetch Douban Rexxar mobile JSON API for clean rating, intro, and poster
        mobile_ua = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15"
        kind_ep = "tv" if is_tv else "movie"
        for ep in (kind_ep, "movie" if kind_ep == "tv" else "tv"):
            try:
                time.sleep(0.8)
                req2 = urllib.request.Request(
                    f"https://m.douban.com/rexxar/api/v2/{ep}/{sid}",
                    headers={
                        "User-Agent": mobile_ua,
                        "Referer": f"https://m.douban.com/movie/subject/{sid}/",
                        "Accept": "application/json",
                    },
                )
                with self._opener.open(req2, timeout=15) as resp2:
                    j = json.loads(resp2.read().decode("utf-8", "replace"))
                if not isinstance(j, dict) or j.get("code"):
                    continue
                rv = (j.get("rating") or {}).get("value")
                try:
                    val = float(rv)
                    if 0 < val <= 10:
                        detail["rating"] = round(val, 1)
                except (TypeError, ValueError):
                    pass
                intro = str(j.get("intro") or "").strip()
                if intro:
                    detail["summary"] = intro
                pic = (j.get("pic") or {}).get("large") or (j.get("pic") or {}).get("normal") or ""
                if pic:
                    detail["poster_url"] = str(pic).strip()
                break
            except Exception as exc:
                LOG.debug("Douban rexxar %s skipped sid=%s: %s", ep, sid, type(exc).__name__)
        return detail

    def _download_poster(self, poster_url: str, target_dir: Path) -> bool:
        poster_path = target_dir / "poster.jpg"
        if poster_path.exists():
            return False
        if not poster_url or not poster_url.startswith("http"):
            return False
        try:
            req = urllib.request.Request(poster_url, headers={"User-Agent": UA, "Referer": "https://movie.douban.com/"})
            with self._opener.open(req, timeout=15) as resp:
                data = resp.read(5 * 1024 * 1024)
            if len(data) < 2048:
                return False
            tmp = poster_path.with_suffix(".jpg.tmp")
            tmp.write_bytes(data)
            try:
                os.chmod(tmp, 0o640)
                gid = grp.getgrnam("emby").gr_gid
                os.chown(tmp, 0, gid)
            except (OSError, KeyError):
                pass
            os.replace(tmp, poster_path)
            return True
        except Exception:
            return False

    def run_cycle(self) -> dict:
        if not self.cfg.enable_douban:
            return {"enabled": False}
        res = self.client.get(
            "Items",
            params={
                "Recursive": "true",
                "IncludeItemTypes": "Movie,Series",
                "Fields": "Overview,Path,ProductionYear,ProviderIds,Taglines",
                "Limit": "2000",
            },
            timeout=25,
        )
        items = res.get("Items") or []
        now = time.time()
        processed = 0
        enriched = 0
        skipped = 0

        for it in items:
            if processed >= self.cfg.douban_batch_limit:
                break
            iid = str(it.get("Id") or "")
            itype = str(it.get("Type") or "")
            name = str(it.get("Name") or "")
            path = str(it.get("Path") or "")
            year = it.get("ProductionYear") if isinstance(it.get("ProductionYear"), int) else None
            overview = str(it.get("Overview") or "")
            has_poster = bool((it.get("ImageTags") or {}).get("Primary"))
            if not path or not any(path.startswith(r) for r in self.cfg.library_roots):
                continue

            pids = it.get("ProviderIds") or {}
            cache_key = f"{itype}:{pids.get('Tmdb') or normalize_text(name)}:{year or ''}"
            cached = self.db.get_douban(cache_key)
            if cached:
                if cached["status"] == "ok":
                    skipped += 1
                    continue
                if cached["status"] == "miss" and (now - cached["updated_at"]) < NEGATIVE_TTL_SEC:
                    skipped += 1
                    continue

            processed += 1
            detail = self.lookup_douban(name, year, is_tv=(itype == "Series"))
            if not detail:
                self.db.put_douban(cache_key, status="miss", title=name)
                time.sleep(self.cfg.douban_delay_seconds)
                continue

            self.db.put_douban(
                cache_key,
                status="ok",
                douban_id=detail["douban_id"],
                title=detail["title"],
                rating=detail["rating"],
                summary=detail["summary"],
                poster_url=detail["poster_url"],
            )

            p = Path(path)
            nfo_path = (p / "tvshow.nfo") if itype == "Series" else p.with_suffix(".nfo")
            root_tag = "tvshow" if itype == "Series" else "movie"
            nfo_changed = False
            poster_saved = False
            if nfo_path.parent.is_dir():
                nfo_changed = patch_nfo_with_douban(
                    nfo_path=nfo_path,
                    root_tag=root_tag,
                    title=name,
                    douban_id=detail["douban_id"],
                    rating=detail["rating"],
                    summary=detail["summary"],
                    existing_overview=overview,
                    write_rating_tagline=self.cfg.douban_write_rating_to_tagline,
                )
                if not has_poster and detail.get("poster_url"):
                    poster_saved = self._download_poster(detail["poster_url"], nfo_path.parent)

            if nfo_changed or poster_saved:
                try:
                    self.client.refresh_item(iid, full=False)
                except Exception:
                    pass
                enriched += 1
                LOG.info(
                    "Douban enriched [%s] %s -> id=%s rating=%s poster=%s",
                    itype, name, detail["douban_id"], detail["rating"], poster_saved,
                )
            time.sleep(self.cfg.douban_delay_seconds)

        return {"processed": processed, "enriched": enriched, "cached_skipped": skipped}
