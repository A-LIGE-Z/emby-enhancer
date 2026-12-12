"""Unified notification dispatcher supporting AstrBot IM API and generic Webhooks.

All credentials stay strictly in the server-local config.json (0600); never
hardcoded in source. Delivery failures are logged and never crash the caller.
"""
import json
import logging
import urllib.request

from .config import EnhancerConfig

LOG = logging.getLogger("emby-enhancer.notifier")


class Notifier:
    def __init__(self, cfg: EnhancerConfig):
        self.cfg = cfg
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @property
    def configured(self) -> bool:
        return bool(
            (self.cfg.notify_astrbot_url and self.cfg.notify_astrbot_umo)
            or self.cfg.notify_webhook_url
        )

    def send(self, title: str, message: str, level: str = "warning") -> dict:
        """Send a notification via all configured channels. Returns per-channel status."""
        results = {}
        full_text = f"{title}\n{message}".strip() if title else message.strip()

        if self.cfg.notify_astrbot_url and self.cfg.notify_astrbot_umo:
            results["astrbot"] = self._send_astrbot(full_text)

        if self.cfg.notify_webhook_url:
            results["webhook"] = self._send_webhook(title, message, level)

        if not results:
            LOG.info("No notification channel configured; alert logged only: %s", full_text[:160])
        return results

    def _send_astrbot(self, text: str) -> dict:
        url = self.cfg.notify_astrbot_url.rstrip("/") + "/api/v1/im/messages"
        payload = json.dumps(
            {"umo": self.cfg.notify_astrbot_umo, "message": text},
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.cfg.notify_astrbot_api_key:
            headers["X-API-Key"] = self.cfg.notify_astrbot_api_key
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        try:
            with self._opener.open(req, timeout=15) as resp:
                body = resp.read(512).decode("utf-8", "replace")
                ok = 200 <= resp.status < 300
                if not ok:
                    LOG.warning("AstrBot notify HTTP %s: %s", resp.status, body[:120])
                return {"ok": ok, "status": resp.status}
        except Exception as exc:
            LOG.warning("AstrBot notify failed: %s", exc)
            return {"ok": False, "error": type(exc).__name__}

    def _send_webhook(self, title: str, message: str, level: str) -> dict:
        payload = json.dumps(
            {"title": title, "message": message, "text": f"{title}\n{message}", "level": level},
            ensure_ascii=False,
        ).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self.cfg.notify_webhook_token:
            headers["Authorization"] = f"Bearer {self.cfg.notify_webhook_token}"
        req = urllib.request.Request(
            self.cfg.notify_webhook_url, data=payload, headers=headers, method="POST"
        )
        try:
            with self._opener.open(req, timeout=15) as resp:
                ok = 200 <= resp.status < 300
                return {"ok": ok, "status": resp.status}
        except Exception as exc:
            LOG.warning("Webhook notify failed: %s", exc)
            return {"ok": False, "error": type(exc).__name__}
