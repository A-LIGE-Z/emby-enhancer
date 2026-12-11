"""Thread-safe Emby REST API client with automatic admin session management."""
import json
import logging
from pathlib import Path
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

LOG = logging.getLogger("emby-enhancer.client")


class EmbyClient:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8096",
        credentials_path: str = "/root/emby-deploy/admin-credentials.json",
        device_id: str = "emby-enhancer-sidecar",
    ):
        self.base_url = base_url.rstrip("/")
        self.credentials_path = Path(credentials_path)
        self.device_id = device_id
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self._lock = threading.RLock()
        self._token: str | None = None
        self._user_id: str | None = None
        self._token_at: float = 0.0

    def _auth_header(self) -> str:
        return (
            f'Emby Client="Emby Enhancer", Device="Server", '
            f'DeviceId="{self.device_id}", Version="1.0.0"'
        )

    def _login(self):
        creds = json.loads(self.credentials_path.read_text(encoding="utf-8"))
        headers = {
            "X-Emby-Authorization": self._auth_header(),
            "Content-Type": "application/json",
        }
        payload = json.dumps(
            {"Username": creds["username"], "Pw": creds["password"]}
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/emby/Users/AuthenticateByName",
            data=payload,
            headers=headers,
            method="POST",
        )
        with self._opener.open(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        self._token = data["AccessToken"]
        self._user_id = (data.get("User") or {}).get("Id")
        self._token_at = time.monotonic()

    def ensure_token(self) -> tuple[str, str | None]:
        with self._lock:
            if not self._token or (time.monotonic() - self._token_at) > 3600:
                self._login()
            return self._token, self._user_id

    def request(self, method: str, path: str, params: dict | None = None, body=None, timeout: int = 20):
        for attempt in range(2):
            token, _ = self.ensure_token()
            url = f"{self.base_url}/emby/{path.lstrip('/')}"
            if params:
                qs = urllib.parse.urlencode(params, doseq=True)
                url = f"{url}{'&' if '?' in url else '?'}{qs}"
            headers = {
                "X-Emby-Authorization": self._auth_header(),
                "X-Emby-Token": token,
            }
            data = None
            if body is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with self._opener.open(req, timeout=timeout) as resp:
                    raw = resp.read()
                    if not raw:
                        return {}
                    return json.loads(raw.decode("utf-8"))
            except urllib.error.HTTPError as exc:
                exc.close()
                if exc.code == 401 and attempt == 0:
                    with self._lock:
                        self._token = None
                    continue
                raise

    def get(self, path: str, params: dict | None = None, timeout: int = 20):
        return self.request("GET", path, params=params, timeout=timeout)

    def post(self, path: str, params: dict | None = None, body=None, timeout: int = 20):
        return self.request("POST", path, params=params, body=body if body is not None else {}, timeout=timeout)

    def get_active_sessions(self) -> list:
        sessions = self.get("Sessions", timeout=10)
        if not isinstance(sessions, list):
            return []
        return [s for s in sessions if s.get("NowPlayingItem")]

    def refresh_item(self, item_id: str, full: bool = False):
        mode = "FullRefresh" if full else "Default"
        self.post(
            f"Items/{urllib.parse.quote(str(item_id))}/Refresh",
            params={
                "Recursive": "true",
                "MetadataRefreshMode": mode,
                "ImageRefreshMode": mode,
                "ReplaceAllMetadata": "true" if full else "false",
                "ReplaceAllImages": "false",
            },
            body={},
            timeout=15,
        )
