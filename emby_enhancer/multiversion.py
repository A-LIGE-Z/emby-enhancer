"""Multi-version media source display beautification and quality-based sorting.

Formats Emby MediaSources names clearly (e.g. "4K · 杜比视界 · HDR · TrueHD Atmos · 59.7GB")
and sorts versions by Resolution > HDR/DV > Audio > Bitrate > Size.
"""
import re


def _detect_resolution(video: dict, name_or_path: str) -> tuple[int, str]:
    h = int(video.get("Height") or 0)
    w = int(video.get("Width") or 0)
    if h >= 2000 or w >= 3600 or re.search(r"\b(2160p|4k|uhd)\b", name_or_path, re.I):
        return 2160, "4K"
    if h >= 1000 or w >= 1800 or re.search(r"\b1080[pi]\b", name_or_path, re.I):
        return 1080, "1080p"
    if h >= 680 or w >= 1200 or re.search(r"\b720p\b", name_or_path, re.I):
        return 720, "720p"
    if h > 0:
        return h, f"{h}p"
    return 0, ""


def _detect_dynamic_range(video: dict, name_or_path: str) -> tuple[int, list[str]]:
    vrange = str(video.get("VideoRange") or "")
    vtitle = str(video.get("DisplayTitle") or "")
    combined = f"{vrange} {vtitle} {name_or_path}"
    tags = []
    score = 0
    if re.search(r"(Dolby\s*Vision|\bDoVi\b|\bDV\b|杜比视界)", combined, re.I):
        tags.append("杜比视界")
        score += 30
    if re.search(r"(HDR\s*Vivid|HDRVivid)", combined, re.I):
        tags.append("HDR Vivid")
        score += 25
    elif re.search(r"(HDR10\+|HDR10Plus)", combined, re.I):
        tags.append("HDR10+")
        score += 22
    elif re.search(r"\bHDR(?:10)?\b", combined, re.I):
        tags.append("HDR")
        score += 18
    elif re.search(r"\bHLG\b", combined, re.I):
        tags.append("HLG")
        score += 12
    return score, tags


def _detect_audio(audio_streams: list[dict], name_or_path: str) -> tuple[int, str]:
    best_score = 0
    best_tag = ""
    for a in audio_streams:
        codec = str(a.get("Codec") or "").lower()
        profile = str(a.get("Profile") or "").lower()
        title = str(a.get("DisplayTitle") or "").lower()
        text = f"{codec} {profile} {title}"
        if "truehd" in text and "atmos" in text:
            sc, tag = 50, "TrueHD Atmos"
        elif "truehd" in text:
            sc, tag = 45, "TrueHD"
        elif "dts" in text and ("dts:x" in text or "dts-x" in text or "dtsx" in text):
            sc, tag = 48, "DTS:X"
        elif "dts-hd ma" in text or "dts-hd.ma" in text or ("dts" in text and "ma" in profile):
            sc, tag = 42, "DTS-HD MA"
        elif ("eac3" in text or "ddp" in text) and "atmos" in text:
            sc, tag = 38, "DDP Atmos"
        elif "flac" in text:
            sc, tag = 35, "FLAC"
        elif "eac3" in text or "ddp" in text:
            sc, tag = 28, "DDP"
        elif "dts" in text:
            sc, tag = 26, "DTS"
        elif "ac3" in text:
            sc, tag = 20, "AC3"
        elif "aac" in text:
            sc, tag = 15, "AAC"
        else:
            sc, tag = 10, codec.upper() if codec else ""
        if sc > best_score:
            best_score, best_tag = sc, tag

    if not best_tag:
        if re.search(r"TrueHD.*Atmos|Atmos.*TrueHD", name_or_path, re.I):
            return 50, "TrueHD Atmos"
        if re.search(r"DTS[:.\-]?X", name_or_path, re.I):
            return 48, "DTS:X"
        if re.search(r"DTS[\-.]?HD[\-. ]?MA", name_or_path, re.I):
            return 42, "DTS-HD MA"
        if re.search(r"DDP.*Atmos|Atmos", name_or_path, re.I):
            return 38, "Atmos"
    return best_score, best_tag


def _detect_source_tag(name_or_path: str) -> tuple[int, str]:
    if re.search(r"\bREMUX\b", name_or_path, re.I):
        return 20, "REMUX"
    if re.search(r"\b(BluRay|Blu-ray|BDRip)\b", name_or_path, re.I):
        return 12, "BluRay"
    if re.search(r"\bWEB-?DL\b", name_or_path, re.I):
        return 8, "WEB-DL"
    return 0, ""


def format_size(size_bytes: int | None) -> str:
    if not size_bytes or size_bytes <= 0:
        return ""
    gib = size_bytes / (1024 ** 3)
    if gib >= 1.0:
        return f"{gib:.1f}GB"
    mib = size_bytes / (1024 ** 2)
    return f"{mib:.0f}MB"


def describe_media_source(ms: dict) -> tuple[tuple, str]:
    """Return (sort_key_desc, pretty_tag) for an Emby MediaSource dict."""
    streams = ms.get("MediaStreams") or []
    videos = [s for s in streams if s.get("Type") == "Video"]
    audios = [s for s in streams if s.get("Type") == "Audio"]
    video = videos[0] if videos else {}
    hint = f"{ms.get('Name') or ''} {ms.get('Path') or ''}"

    res_val, res_tag = _detect_resolution(video, hint)
    hdr_score, hdr_tags = _detect_dynamic_range(video, hint)
    aud_score, aud_tag = _detect_audio(audios, hint)
    src_score, src_tag = _detect_source_tag(hint)
    bitrate = int(ms.get("Bitrate") or video.get("BitRate") or 0)
    size = int(ms.get("Size") or 0)

    parts = [p for p in [res_tag, src_tag, *hdr_tags, aud_tag, format_size(size)] if p]
    label = " · ".join(parts) if parts else str(ms.get("Name") or "默认版本")
    sort_key = (res_val, hdr_score, src_score, aud_score, bitrate, size)
    return sort_key, label


def beautify_media_sources(media_sources: list[dict], only_when_multiple: bool = True) -> list[dict]:
    """Sort and beautify MediaSources names. Safe no-op when single version if only_when_multiple=True."""
    if not isinstance(media_sources, list) or not media_sources:
        return media_sources
    if only_when_multiple and len(media_sources) < 2:
        return media_sources

    decorated = []
    seen_labels: dict[str, int] = {}
    for idx, ms in enumerate(media_sources):
        if not isinstance(ms, dict):
            decorated.append(((0, 0, 0, 0, 0, 0), idx, ms, None))
            continue
        sort_key, label = describe_media_source(ms)
        decorated.append((sort_key, idx, ms, label))

    decorated.sort(key=lambda x: x[0], reverse=True)
    result = []
    for _, _, ms, label in decorated:
        if label is not None:
            cnt = seen_labels.get(label, 0) + 1
            seen_labels[label] = cnt
            final_label = label if cnt == 1 else f"{label} #{cnt}"
            ms = dict(ms)
            ms["Name"] = final_label
        result.append(ms)
    return result
