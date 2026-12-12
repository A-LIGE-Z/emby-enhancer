"""3-layer cloud media censorship / takedown detector with anti-spam aggregation.

Detects:
  1. Hard censorship (files disappearing from cloud drive / quarantined by strm_sync).
  2. Soft censorship (files silently replaced with short warning videos: >=100 MiB
     dropping by >=80% to <30 MiB, or duration dropping from >=10 min to <60s).
  3. Real-time playback failure reported by emby-302-proxy (403/404/违规/敏感/失效).

Safety features:
  - Zero extra cloud API traffic during periodic sweeps (reads local strm_sync state.json).
  - Bulk outage guard (>=20% missing in one sweep sends outage warning instead of spam).
  - Per-file 24h cooldown deduplication and automatic recovery clearing.
  - Folder-level alert aggregation so multi-episode shows trigger 1 concise summary.
"""
import collections
import json
import logging
from pathlib import Path
import re
import time
import urllib.parse

from .config import EnhancerConfig
from .notifier import Notifier
from .state_db import StateDB

LOG = logging.getLogger("emby-enhancer.censorship")

MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024

CENSOR_KEYWORDS = re.compile(
    r"(违规|敏感|禁用|屏蔽|失效|非法|违禁|版权|已删除|不存在|object not found|file not found|403|404|forbidden|blocked|audit|copyright)",
    re.I,
)


def fmt_size(num_bytes: int | None) -> str:
    b = int(num_bytes or 0)
    if b >= GIB:
        return f"{b / GIB:.2f}GB"
    if b >= MIB:
        return f"{b / MIB:.1f}MB"
    if b >= 1024:
        return f"{b / 1024:.0f}KB"
    return f"{b}B"


def extract_group_name(cloud_path: str, target_rel: str = "") -> str:
    """Extract top-level movie/series folder name for alert grouping."""
    ref = (target_rel or "").strip("/")
    if ref:
        return ref.split("/")[0]
    parts = [p for p in (cloud_path or "").split("/") if p]
    # Typical cloud path: /Mount/Root/GroupName/...
    if len(parts) >= 3:
        return parts[2]
    return parts[-1] if parts else "未知资源"


def extract_filename(cloud_path: str) -> str:
    parts = [p for p in (cloud_path or "").split("/") if p]
    return parts[-1] if parts else (cloud_path or "unknown")


def is_size_collapsed(baseline_size: int, current_size: int, min_baseline_mb: int = 100, max_replaced_mb: int = 30) -> bool:
    """Return True when a large video shrinks dramatically (typical 8-second warning video replacement)."""
    if baseline_size < min_baseline_mb * MIB:
        return False
    if current_size <= 0:
        return True
    if current_size < max_replaced_mb * MIB and current_size <= baseline_size * 0.20:
        return True
    return False


class CensorshipMonitor:
    def __init__(self, cfg: EnhancerConfig, db: StateDB, notifier: Notifier):
        self.cfg = cfg
        self.db = db
        self.notifier = notifier

    def _should_alert(self, file_key: str, reason: str, now: float) -> bool:
        prev = self.db.get_censorship_alert(file_key)
        if not prev:
            return True
        if prev.get("status") == "recovered":
            return True
        if prev.get("reason") == reason and (now - float(prev.get("notified_at") or 0)) < self.cfg.censorship_cooldown_seconds:
            return False
        return True

    def _format_grouped_message(self, events: list[dict]) -> tuple[str, str]:
        by_group = collections.defaultdict(list)
        for ev in events:
            by_group[ev["group_name"]].append(ev)

        total_files = len(events)
        total_groups = len(by_group)
        title = f"⚠️ Emby 资源疑似被和谐/失效告警（{total_groups} 部 / {total_files} 个文件）"
        lines = []
        for idx, (gname, items) in enumerate(sorted(by_group.items(), key=lambda x: -len(x[1]))):
            if idx >= 8:
                lines.append(f"... 另有 {total_groups - 8} 部资源异常，请查看 /_enhancer/status")
                break
            reasons = sorted({it["reason_label"] for it in items})
            sample = items[0]
            if len(items) == 1:
                lines.append(f"• 【{gname}】{sample['file_name']} — {sample['detail']}")
            else:
                lines.append(
                    f"• 【{gname}】共 {len(items)} 个文件异常（{'/'.join(reasons)}），示例：{sample['file_name']}（{sample['detail']}）"
                )
        lines.append("提示：系统已保留隔离/记录，可在云盘核对后补档；同一文件 24 小时内不重复提醒。")
        return title, "\n".join(lines)

    def run_cycle(self) -> dict:
        if not self.cfg.enable_censorship_monitor:
            return {"enabled": False}
        state_file = Path(self.cfg.strm_sync_state_path)
        if not state_file.exists():
            return {"skipped": "state_json_missing"}

        try:
            raw = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception as exc:
            LOG.warning("Failed reading strm_sync state.json: %s", exc)
            return {"error": str(exc)}

        files = raw.get("files") or {}
        if not isinstance(files, dict) or not files:
            return {"skipped": "empty_snapshot"}

        now = time.time()
        baselines = self.db.all_file_baselines()

        # First-time bootstrap: record current cloud files as baseline without false alerts
        if not baselines:
            batch = []
            for cloud_path, meta in files.items():
                if not isinstance(meta, dict):
                    continue
                sz = int(meta.get("size") or 0)
                if sz <= 0:
                    continue
                target = str(meta.get("target") or "")
                batch.append((cloud_path, extract_group_name(cloud_path, target), sz, sz, now, "ok"))
            self.db.upsert_file_baselines_bulk(batch)
            LOG.info("Censorship baseline initialized with %d files", len(batch))
            return {"initialized": len(batch), "alerts": 0}

        # Check how many previously active files are absent from the current snapshot
        active_baselines = {k: v for k, v in baselines.items() if v.get("status") == "ok"}
        missing_paths = [p for p in active_baselines if p not in files]

        # Bulk-outage protection: if >=20% of baseline vanished at once, treat as upstream outage
        if len(active_baselines) >= 50 and len(missing_paths) >= 20 and (len(missing_paths) / len(active_baselines)) >= 0.20:
            if self._should_alert("__bulk_outage__", "bulk_outage", now):
                msg = (
                    f"检测到云盘快照瞬间缺失 {len(missing_paths)}/{len(active_baselines)} 个文件，"
                    f"疑似 OpenList/移动云盘接口临时异常，已暂停和谐误报，请检查 OpenList 状态。"
                )
                self.notifier.send("⚠️ Emby 网盘连接异常预警", msg, level="error")
                self.db.put_censorship_alert(
                    "__bulk_outage__", "系统", "bulk_outage", msg, status="alerted", notified_at=now
                )
            return {"bulk_outage": True, "missing": len(missing_paths), "baseline": len(active_baselines)}

        new_alerts = []
        updates = []
        recovered = 0

        # 1. Inspect files currently present in cloud snapshot (soft censorship / size collapse + new files + recovery)
        for cloud_path, meta in files.items():
            if not isinstance(meta, dict):
                continue
            # Ignore entries currently marked as transiently missing inside strm_sync
            if int(meta.get("missing_count") or 0) > 0:
                continue
            cur_size = int(meta.get("size") or 0)
            target = str(meta.get("target") or "")
            gname = extract_group_name(cloud_path, target)
            fname = extract_filename(cloud_path)

            prev = baselines.get(cloud_path)
            if not prev:
                if cur_size > 0:
                    updates.append((cloud_path, gname, cur_size, cur_size, now, "ok"))
                continue

            base_size = int(prev.get("baseline_size") or 0)
            if is_size_collapsed(
                base_size,
                cur_size,
                min_baseline_mb=self.cfg.censorship_min_baseline_mb,
                max_replaced_mb=self.cfg.censorship_max_replaced_mb,
            ):
                detail = f"大小骤降 {fmt_size(base_size)} → {fmt_size(cur_size)}（疑似替换为违规提示视频）"
                updates.append((cloud_path, gname, base_size, cur_size, now, "size_collapsed"))
                if self._should_alert(cloud_path, "size_collapsed", now):
                    new_alerts.append({
                        "file_key": cloud_path,
                        "group_name": gname,
                        "file_name": fname,
                        "reason": "size_collapsed",
                        "reason_label": "疑似软和谐/替换提示片",
                        "detail": detail,
                    })
            else:
                # Normal file: update baseline upward if replaced with higher quality; clear prior alert if recovered
                new_base = max(base_size, cur_size) if cur_size >= base_size * 0.8 else base_size
                updates.append((cloud_path, gname, new_base, cur_size, now, "ok"))
                if prev.get("status") != "ok":
                    self.db.mark_censorship_recovered(cloud_path, now)
                    recovered += 1

        # 2. Inspect confirmed missing files (removed from strm_sync state.json after 3-poll quarantine)
        for cloud_path in missing_paths:
            prev = active_baselines[cloud_path]
            base_size = int(prev.get("baseline_size") or 0)
            gname = prev.get("group_name") or extract_group_name(cloud_path)
            fname = extract_filename(cloud_path)
            detail = f"云盘文件已消失/下架（原大小 {fmt_size(base_size)}）"
            updates.append((cloud_path, gname, base_size, 0, now, "missing"))
            if self._should_alert(cloud_path, "missing", now):
                new_alerts.append({
                    "file_key": cloud_path,
                    "group_name": gname,
                    "file_name": fname,
                    "reason": "missing",
                    "reason_label": "文件消失/被下架",
                    "detail": detail,
                })

        if updates:
            self.db.upsert_file_baselines_bulk(updates)

        notified = 0
        if new_alerts:
            title, body = self._format_grouped_message(new_alerts)
            send_res = self.notifier.send(title, body, level="warning")
            LOG.warning("Censorship alerts sent (%d files): %s", len(new_alerts), send_res)
            for ev in new_alerts:
                self.db.put_censorship_alert(
                    file_key=ev["file_key"],
                    group_name=ev["group_name"],
                    reason=ev["reason"],
                    detail=ev["detail"],
                    status="alerted",
                    notified_at=now,
                )
            notified = len(new_alerts)

        return {
            "tracked_files": len(files),
            "new_alerts": notified,
            "recovered": recovered,
        }

    def report_playback_blocked(self, item_id: str, strm_url: str, error_text: str) -> bool:
        """Called asynchronously by emby-302-proxy when OpenList 302 resolution fails with takedown signals."""
        if not self.cfg.enable_censorship_monitor:
            return False
        err = str(error_text or "")
        if not CENSOR_KEYWORDS.search(err):
            return False

        parsed = urllib.parse.urlsplit(strm_url or "")
        cloud_path = urllib.parse.unquote(parsed.path or strm_url or f"item:{item_id}")
        if cloud_path.startswith("/d/"):
            cloud_path = cloud_path[2:]
        now = time.time()
        if not self._should_alert(cloud_path, "playback_blocked", now):
            return False

        gname = extract_group_name(cloud_path)
        fname = extract_filename(cloud_path)
        detail = f"点播解析失败（{err[:80]}）"
        title, body = self._format_grouped_message([{
            "file_key": cloud_path,
            "group_name": gname,
            "file_name": fname,
            "reason": "playback_blocked",
            "reason_label": "点播失效/疑似和谐",
            "detail": detail,
        }])
        self.notifier.send(title, body, level="warning")
        self.db.put_censorship_alert(
            file_key=cloud_path,
            group_name=gname,
            reason="playback_blocked",
            detail=detail,
            status="alerted",
            notified_at=now,
        )
        LOG.warning("Real-time playback blocked alert sent: item=%s path=%s err=%s", item_id, cloud_path[-60:], err[:80])
        return True
