"""Lightweight OpenList API client with 512-byte Range + video magic-byte verification.

Used exclusively by CensorshipMonitor for low-rate directory snapshots and L2 deep
link verification. Never hardcodes credentials; reads from server-local config.json.
"""
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

LOG = logging.getLogger("emby-enhancer.openlist")

VIDEO_EXTS = {
    ".mkv", ".mp4", ".m4v", ".mov", ".avi", ".flv", ".ts", ".m2ts", ".mts",
    ".wmv", ".rm", ".rmvb", ".webm", ".mpg", ".mpeg", ".vob",
}

RE_CONTENT_RANGE = re.compile(r"bytes\s+\d+-\d+/(\d+)", re.I)
RE_HTML_OR_JSON_CT = re.compile(r"^(?:text/(?:html|plain)|application/(?:json|xml))", re.I)


def is_video_path(path: str) -> bool:
    low = (path or "").lower()
    return any(low.endswith(ext) for ext in VIDEO_EXTS)


def validate_video_magic(path: str, head: bytes) -> tuple[bool, str]:
    """Check whether the first <=512 bytes match a plausible video container header."""
    if not head:
        return False, "空响应体"
    # Detect disguised HTML/JSON error pages regardless of extension
    stripped = head.lstrip()
    if stripped.startswith((b"<!DOCTYPE", b"<!doctype", b"<html", b"<HTML", b"<?xml", b'{"code":', b'{"error"')):
        return False, "返回内容疑似网页/JSON拦截提示"
    low = (path or "").lower()
    if low.endswith((".mkv", ".webm")):
        if head.startswith(b"\x1a\x45\xdf\xa3"):
            return True, "ebml"
        return False, f"MKV/WebM魔数异常({head[:4].hex()})"
    if low.endswith((".mp4", ".m4v", ".mov")):
        if b"ftyp" in head[:32] or b"moov" in head[:32] or b"mdat" in head[:32] or b"wide" in head[:32]:
            return True, "isobmff"
        return False, f"MP4/MOV魔数异常({head[:8].hex()})"
    if low.endswith(".avi"):
        if head.startswith(b"RIFF") and b"AVI " in head[:16]:
            return True, "avi"
        return False, f"AVI魔数异常({head[:8].hex()})"
    if low.endswith(".flv"):
        if head.startswith(b"FLV"):
            return True, "flv"
        return False, f"FLV魔数异常({head[:4].hex()})"
    if low.endswith((".ts", ".m2ts", ".mts")):
        # TS packets start with 0x47 (every 188B); M2TS has 4-byte timestamp before 0x47 (every 192B)
        if head[0:1] == b"\x47" or head[4:5] == b"\x47":
            return True, "mpegts"
        return False, f"TS/M2TS魔数异常({head[:8].hex()})"
    if low.endswith((".rm", ".rmvb")):
        if head.startswith(b".RMF"):
            return True, "rmf"
        return False, f"RM/RMVB魔数异常({head[:4].hex()})"
    if low.endswith(".wmv"):
        if head.startswith(b"\x30\x26\xb2\x75"):
            return True, "asf"
        return False, f"WMV魔数异常({head[:4].hex()})"
    if low.endswith((".mpg", ".mpeg", ".vob")):
        if head.startswith((b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3")):
            return True, "mpegps"
        return False, f"MPEG魔数异常({head[:4].hex()})"
    return True, "unchecked_ext"


class OpenListError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(f"code={code} {message}")
        self.code = code
        self.message = message


class OpenListClient:
    def __init__(self, base_url: str, username: str = "", password: str = ""):
        self.base_url = (base_url or "http://127.0.0.1:5244").rstrip("/")
        self.username = username
        self.password = password
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._lock = threading.RLock()
        self._token: str | None = None
        self._token_at: float = 0.0

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.username and self.password)

    def _login(self):
        req = urllib.request.Request(
            f"{self.base_url}/api/auth/login",
            data=json.dumps({"username": self.username, "password": self.password}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self._opener.open(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        if data.get("code") != 200 or not (data.get("data") or {}).get("token"):
            raise OpenListError(int(data.get("code") or 500), str(data.get("message") or "login failed"))
        self._token = data["data"]["token"]
        self._token_at = time.monotonic()

    def _ensure_token(self) -> str:
        with self._lock:
            if not self._token or (time.monotonic() - self._token_at) > 3600:
                self._login()
            return self._token

    def call(self, endpoint: str, body: dict, timeout: int = 25) -> dict:
        for attempt in range(2):
            tok = self._ensure_token()
            req = urllib.request.Request(
                f"{self.base_url}{endpoint}",
                data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": tok},
                method="POST",
            )
            try:
                with self._opener.open(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
            except urllib.error.HTTPError as exc:
                raw = exc.read(512).decode("utf-8", "replace")
                exc.close()
                if exc.code == 401 and attempt == 0:
                    with self._lock:
                        self._token = None
                    continue
                raise OpenListError(exc.code, raw[:180]) from None
            code = int(data.get("code") or 0)
            if code == 401 and attempt == 0:
                with self._lock:
                    self._token = None
                continue
            if code != 200:
                raise OpenListError(code, str(data.get("message") or ""))
            return data.get("data") or {}
        raise OpenListError(401, "authentication retry exhausted")

    def list_dir(self, path: str, refresh: bool = False) -> list[dict]:
        """Return all entries in a directory using pagination."""
        page = 1
        per_page = 200
        out: list[dict] = []
        while True:
            data = self.call(
                "/api/fs/list",
                {"path": path, "password": "", "page": page, "per_page": per_page, "refresh": refresh},
                timeout=30,
            )
            content = data.get("content") or []
            out.extend(content)
            total = int(data.get("total") or len(out))
            if not content or len(out) >= total or len(content) < per_page:
                break
            page += 1
        return out

    def list_storages(self) -> list[dict]:
        tok = self._ensure_token()
        req = urllib.request.Request(
            f"{self.base_url}/api/admin/storage/list",
            headers={"Authorization": tok},
            method="GET",
        )
        with self._opener.open(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        if data.get("code") != 200:
            return []
        return (data.get("data") or {}).get("content") or []

    def get_link(self, path: str) -> tuple[str, dict]:
        data = self.call("/api/fs/link", {"path": path}, timeout=25)
        url = str(data.get("url") or data.get("URL") or "").strip()
        if not url:
            raise OpenListError(500, "empty download url")
        raw_hdrs = data.get("header") or data.get("Header") or {}
        headers = {
            k: (v[0] if isinstance(v, list) and v else str(v))
            for k, v in raw_hdrs.items()
            if k.lower() not in ("host", "content-length", "connection", "transfer-encoding")
        }
        headers.setdefault("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")
        return url, headers

    def probe_file_512b(self, cloud_path: str, refresh_parent: bool = False) -> dict:
        """Deep-probe a cloud file using /api/fs/link + Range: bytes=0-511 (0.5 KiB total).

        Returns a structured dict:
          {
            "ok": bool,
            "kind": "ok" | "blocked" | "missing" | "bad_content" | "transient",
            "http_status": int,
            "real_size": int | None,
            "content_type": str,
            "magic": str,
            "detail": str,
          }
        """
        if refresh_parent:
            parent = "/" + "/".join(p for p in cloud_path.split("/")[:-1] if p)
            try:
                self.list_dir(parent or "/", refresh=True)
            except Exception:
                pass

        try:
            url, headers = self.get_link(cloud_path)
        except OpenListError as exc:
            msg = exc.message or ""
            if exc.code == 404 or "not found" in msg.lower() or "不存在" in msg:
                return {"ok": False, "kind": "missing", "http_status": exc.code, "real_size": None, "content_type": "", "magic": "", "detail": f"OpenList link {exc.code}: {msg[:100]}"}
            if exc.code in (403, 451) or any(k in msg for k in ("违规", "敏感", "禁用", "违禁", "屏蔽", "版权")):
                return {"ok": False, "kind": "blocked", "http_status": exc.code, "real_size": None, "content_type": "", "magic": "", "detail": f"OpenList link {exc.code}: {msg[:100]}"}
            return {"ok": False, "kind": "transient", "http_status": exc.code, "real_size": None, "content_type": "", "magic": "", "detail": f"OpenList link transient {exc.code}: {msg[:100]}"}
        except Exception as exc:
            return {"ok": False, "kind": "transient", "http_status": 0, "real_size": None, "content_type": "", "magic": "", "detail": f"OpenList link err: {type(exc).__name__}"}

        req = urllib.request.Request(url, headers={**headers, "Range": "bytes=0-511"}, method="GET")
        try:
            with self._opener.open(req, timeout=15) as resp:
                status = resp.status
                ct = resp.headers.get("Content-Type", "")
                cr = resp.headers.get("Content-Range", "")
                cl = resp.headers.get("Content-Length", "")
                head = resp.read(512)
        except urllib.error.HTTPError as exc:
            body_preview = ""
            try:
                body_preview = exc.read(256).decode("utf-8", "replace")
            except Exception:
                pass
            code = exc.code
            exc.close()
            if code in (403, 451):
                return {"ok": False, "kind": "blocked", "http_status": code, "real_size": None, "content_type": "", "magic": "", "detail": f"CDN HTTP {code} {body_preview[:80]}"}
            if code == 404:
                return {"ok": False, "kind": "missing", "http_status": code, "real_size": None, "content_type": "", "magic": "", "detail": f"CDN HTTP 404 {body_preview[:80]}"}
            return {"ok": False, "kind": "transient", "http_status": code, "real_size": None, "content_type": "", "magic": "", "detail": f"CDN HTTP {code}"}
        except Exception as exc:
            return {"ok": False, "kind": "transient", "http_status": 0, "real_size": None, "content_type": "", "magic": "", "detail": f"CDN net err: {type(exc).__name__}"}

        real_size = None
        m = RE_CONTENT_RANGE.search(cr)
        if m:
            real_size = int(m.group(1))
        elif status == 200 and cl.isdigit():
            real_size = int(cl)

        # Video-specific content-type & header magic verification
        if is_video_path(cloud_path):
            if RE_HTML_OR_JSON_CT.search(ct):
                return {"ok": False, "kind": "bad_content", "http_status": status, "real_size": real_size, "content_type": ct, "magic": "", "detail": f"视频返回非媒体类型 Content-Type={ct}"}
            magic_ok, magic_info = validate_video_magic(cloud_path, head)
            if not magic_ok:
                return {"ok": False, "kind": "bad_content", "http_status": status, "real_size": real_size, "content_type": ct, "magic": magic_info, "detail": f"视频文件头异常: {magic_info}"}
            return {"ok": True, "kind": "ok", "http_status": status, "real_size": real_size, "content_type": ct, "magic": magic_info, "detail": "ok"}

        return {"ok": True, "kind": "ok", "http_status": status, "real_size": real_size, "content_type": ct, "magic": "non_video", "detail": "ok"}
