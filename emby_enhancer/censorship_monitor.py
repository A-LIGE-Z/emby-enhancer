"""Dual-tier, load-aware, high-precision OpenList censorship & takedown monitor.

Architecture:
  - Tier 0 (Real-time): emby-302-proxy reports 403/404/violation errors immediately.
  - Tier 1 (Daily, 24h cycle): Priority mounts (e.g. primary Emby media mount).
    Zero-cost L1 reuse of strm_sync state.json + daily L1 for non-strm subdirs +
    dynamically paced L2 512-byte Range & video magic-byte probe.
  - Tier 2 (3-5 day cycle): Secondary/archive mounts. Daily low-rate L1 crawl +
    ultra-low-rate L2 512-byte Range probe completing once every ~3.5-4.5 days.

Anti-load & Anti-false-positive guarantees:
  1. 4-layer load shedding: yields on CPU load1 >= max_load1, low available RAM,
     daily backup blackout window (02:50-04:10), or active Emby playback/scan.
  2. Mandatory 15-minute double-confirm: first anomaly enters pending_verify and
     is re-checked with refresh=True before any notification is ever emitted.
  3. Outage guard: >=20% sudden vanish triggers single outage alert, never flood.
  4. Temporary staging/transfer prefixes can ignore missing-file alerts while still
     catching soft censorship / 403 violations.
"""
import collections
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import time
import urllib.parse

from .config import EnhancerConfig
from .emby_client import EmbyClient
from .notifier import Notifier
from .openlist_client import OpenListClient, is_video_path
from .state_db import StateDB

LOG = logging.getLogger("emby-enhancer.censorship")

MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024

CENSOR_KEYWORDS = re.compile(
    r"(违规|敏感|禁用|屏蔽|失效|非法|违禁|版权|已删除|不存在|object not found|file not found|403|404|451|forbidden|blocked|audit|copyright)",
    re.I,
)

HIGH_CONFIDENCE_REASONS = {"blocked", "bad_content", "size_collapsed", "playback_blocked"}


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
    ref = (target_rel or "").strip("/")
    if ref:
        return ref.split("/")[0]
    parts = [p for p in (cloud_path or "").split("/") if p]
    if len(parts) >= 3:
        return parts[2]
    return parts[-1] if parts else "未知资源"


def extract_filename(cloud_path: str) -> str:
    parts = [p for p in (cloud_path or "").split("/") if p]
    return parts[-1] if parts else (cloud_path or "unknown")


def is_size_collapsed(
    baseline_size: int,
    current_size: int,
    min_baseline_mb: int = 100,
    max_replaced_mb: int = 30,
) -> bool:
    """Return True when a large file shrinks dramatically (e.g. replaced by an 8s warning clip)."""
    if baseline_size < min_baseline_mb * MIB:
        return False
    if current_size <= 0:
        return True
    if current_size < max_replaced_mb * MIB and current_size <= baseline_size * 0.20:
        return True
    return False


def parse_hhmm(hhmm: str) -> int:
    try:
        h, m = hhmm.strip().split(":", 1)
        return int(h) * 60 + int(m)
    except Exception:
        return -1


def in_blackout_window(start_hhmm: str, end_hhmm: str, now_dt: datetime | None = None) -> bool:
    s = parse_hhmm(start_hhmm)
    e = parse_hhmm(end_hhmm)
    if s < 0 or e < 0 or s == e:
        return False
    dt = now_dt or datetime.now()
    cur = dt.hour * 60 + dt.minute
    if s < e:
        return s <= cur < e
    return cur >= s or cur < e


def read_system_load1() -> float:
    try:
        return float(Path("/proc/loadavg").read_text(encoding="utf-8").split()[0])
    except Exception:
        return 0.0


def parse_cpuset_count(spec: str) -> int:
    total = 0
    for part in (spec or "").strip().split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            if a.isdigit() and b.isdigit() and int(b) >= int(a):
                total += int(b) - int(a) + 1
        elif part.isdigit():
            total += 1
    return total


def read_cgroup_cpu_info() -> tuple[int, float] | None:
    """Read (usage_usec, effective_cores) from cgroup v2 or v1, or None if unavailable."""
    candidates = [float(os.cpu_count() or 1)]

    # cgroup v2
    v2_stat = Path("/sys/fs/cgroup/cpu.stat")
    if v2_stat.exists():
        try:
            usage_usec = None
            for line in v2_stat.read_text(encoding="utf-8").splitlines():
                if line.startswith("usage_usec "):
                    usage_usec = int(line.split()[1])
                    break
            if usage_usec is not None:
                cmax = Path("/sys/fs/cgroup/cpu.max")
                if cmax.exists():
                    parts = cmax.read_text(encoding="utf-8").strip().split()
                    if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit() and int(parts[1]) > 0:
                        candidates.append(int(parts[0]) / int(parts[1]))
                for cp in ("/sys/fs/cgroup/cpuset.cpus.effective", "/sys/fs/cgroup/cpuset.cpus"):
                    p = Path(cp)
                    if p.exists():
                        cnt = parse_cpuset_count(p.read_text(encoding="utf-8"))
                        if cnt > 0:
                            candidates.append(float(cnt))
                            break
                return usage_usec, max(0.25, min(candidates))
        except Exception:
            pass

    # cgroup v1
    for acct in ("/sys/fs/cgroup/cpuacct/cpuacct.usage", "/sys/fs/cgroup/cpu,cpuacct/cpuacct.usage"):
        p_acct = Path(acct)
        if p_acct.exists():
            try:
                usage_usec = int(p_acct.read_text(encoding="utf-8").strip()) // 1000
                for qdir in ("/sys/fs/cgroup/cpu", "/sys/fs/cgroup/cpu,cpuacct"):
                    pq = Path(qdir) / "cpu.cfs_quota_us"
                    pp = Path(qdir) / "cpu.cfs_period_us"
                    if pq.exists() and pp.exists():
                        q = int(pq.read_text(encoding="utf-8").strip())
                        per = int(pp.read_text(encoding="utf-8").strip())
                        if q > 0 and per > 0:
                            candidates.append(q / per)
                            break
                p_set = Path("/sys/fs/cgroup/cpuset/cpuset.cpus")
                if p_set.exists():
                    cnt = parse_cpuset_count(p_set.read_text(encoding="utf-8"))
                    if cnt > 0:
                        candidates.append(float(cnt))
                return usage_usec, max(0.25, min(candidates))
            except Exception:
                pass
    return None


class ContainerCpuSampler:
    """Non-blocking delta sampler for true container CPU utilization (ignores shared-host loadavg)."""

    def __init__(self):
        self._prev_ts: float | None = None
        self._prev_usec: int | None = None
        self._last_pct: float | None = None

    def sample_pct(self) -> float | None:
        info = read_cgroup_cpu_info()
        if info is None:
            return None
        usec, cores = info
        now = time.monotonic()
        if self._prev_ts is None or self._prev_usec is None:
            self._prev_ts = now
            self._prev_usec = usec
            # One-time tiny calibration window so cold-start checks get a real reading
            time.sleep(0.15)
            info2 = read_cgroup_cpu_info()
            if info2 is None:
                return None
            usec2, cores2 = info2
            now2 = time.monotonic()
            dt = max(1e-3, now2 - self._prev_ts)
            pct = max(0.0, min(100.0, ((usec2 - self._prev_usec) / 1e6) / (dt * cores2) * 100.0))
            self._prev_ts = now2
            self._prev_usec = usec2
            self._last_pct = round(pct, 1)
            return self._last_pct

        dt = now - self._prev_ts
        if dt < 0.5:
            return self._last_pct
        pct = max(0.0, min(100.0, ((usec - self._prev_usec) / 1e6) / (dt * cores) * 100.0))
        self._prev_ts = now
        self._prev_usec = usec
        self._last_pct = round(pct, 1)
        return self._last_pct


def read_avail_memory_mb() -> float:
    """Return conservative available memory in MiB (accounting for cgroup v1/v2 limits when present)."""
    avail_mb = None
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                avail_mb = int(line.split()[1]) / 1024.0
                break
    except Exception:
        pass

    # Check cgroup v2 hard limit headroom if inside a container
    try:
        cmax_raw = Path("/sys/fs/cgroup/memory.max").read_text(encoding="utf-8").strip()
        ccur_raw = Path("/sys/fs/cgroup/memory.current").read_text(encoding="utf-8").strip()
        if cmax_raw.isdigit() and ccur_raw.isdigit():
            reclaimable = 0
            pstat = Path("/sys/fs/cgroup/memory.stat")
            if pstat.exists():
                for line in pstat.read_text(encoding="utf-8").splitlines():
                    if line.startswith("inactive_file "):
                        reclaimable = int(line.split()[1])
                        break
            eff_used = max(0, int(ccur_raw) - reclaimable)
            cg_avail = max(0.0, (int(cmax_raw) - eff_used) / MIB)
            avail_mb = cg_avail if avail_mb is None else min(avail_mb, cg_avail)
    except Exception:
        pass

    # Check cgroup v1 hard limit headroom (common on Kubernetes/containerd hosts)
    try:
        lim_p = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")
        use_p = Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")
        if lim_p.exists() and use_p.exists():
            lim = int(lim_p.read_text(encoding="utf-8").strip())
            used = int(use_p.read_text(encoding="utf-8").strip())
            if 0 < lim < (1 << 50):
                reclaimable = 0
                pstat = Path("/sys/fs/cgroup/memory/memory.stat")
                if pstat.exists():
                    for line in pstat.read_text(encoding="utf-8").splitlines():
                        if line.startswith("total_inactive_file ") or line.startswith("inactive_file "):
                            reclaimable = max(reclaimable, int(line.split()[1]))
                eff_used = max(0, used - reclaimable)
                cg_avail = max(0.0, (lim - eff_used) / MIB)
                avail_mb = cg_avail if avail_mb is None else min(avail_mb, cg_avail)
    except Exception:
        pass

    return round(avail_mb, 1) if avail_mb is not None else 9999.0


class CensorshipMonitor:
    def __init__(
        self,
        cfg: EnhancerConfig,
        db: StateDB,
        notifier: Notifier,
        openlist: OpenListClient | None = None,
        emby_client: EmbyClient | None = None,
    ):
        self.cfg = cfg
        self.db = db
        self.notifier = notifier
        self.openlist = openlist or OpenListClient(
            cfg.openlist_url, cfg.openlist_username, cfg.openlist_password
        )
        self.emby_client = emby_client
        self._last_emby_busy_check = 0.0
        self._emby_busy_cached = (False, "")
        self._last_deep_at = {"daily": 0.0, "cycle4d": 0.0}
        self._last_l1_at: dict[str, float] = {}
        self._last_yield_reason = ""
        self._cpu_sampler = ContainerCpuSampler()
        self._last_cpu_pct: float | None = None
        self._last_avail_mem_mb: float | None = None

    def read_container_cpu_pct(self) -> float | None:
        return self._cpu_sampler.sample_pct()

    def guard_snapshot(self) -> dict:
        return {
            "container_cpu_pct": self._last_cpu_pct,
            "avail_mem_mb": self._last_avail_mem_mb,
            "max_cpu_pct": self.cfg.censorship_max_cpu_pct,
            "min_avail_mem_mb": self.cfg.censorship_min_avail_mem_mb,
            "yield_reason": self._last_yield_reason,
        }

    def _ignore_missing(self, cloud_path: str) -> bool:
        for pref in self.cfg.censorship_ignore_missing_prefixes or []:
            p = pref.rstrip("/")
            if p and (cloud_path == p or cloud_path.startswith(p + "/")):
                return True
        return False

    def _is_excluded(self, name: str) -> bool:
        return name in set(self.cfg.censorship_exclude_names or [])

    def _tier_for_path(self, cloud_path: str) -> tuple[str, str]:
        for m in self.cfg.censorship_daily_mounts or []:
            mp = m.rstrip("/")
            if cloud_path == mp or cloud_path.startswith(mp + "/"):
                return mp, "daily"
        for m in self.cfg.censorship_other_mounts or []:
            mp = m.rstrip("/")
            if cloud_path == mp or cloud_path.startswith(mp + "/"):
                return mp, "cycle4d"
        parts = [p for p in cloud_path.split("/") if p]
        return (f"/{parts[0]}" if parts else ""), "daily"

    def _check_emby_busy(self) -> tuple[bool, str]:
        if self.emby_client is None:
            return False, ""
        now = time.monotonic()
        if (now - self._last_emby_busy_check) < 30.0:
            return self._emby_busy_cached
        busy = False
        reason = ""
        try:
            if self.emby_client.get_active_sessions():
                busy, reason = True, "emby_active_playback"
            else:
                tasks = self.emby_client.get("ScheduledTasks", timeout=10)
                if isinstance(tasks, list) and any(
                    t.get("Key") == "RefreshLibrary" and t.get("State") == "Running"
                    for t in tasks
                ):
                    busy, reason = True, "emby_library_scan"
        except Exception:
            pass
        self._emby_busy_cached = (busy, reason)
        self._last_emby_busy_check = now
        return busy, reason

    def can_run_heavy_work(self, now_dt: datetime | None = None) -> tuple[bool, str]:
        """4-layer load guard: blackout window, container CPU% (or bare-metal load1), avail RAM, Emby activity."""
        if in_blackout_window(self.cfg.censorship_blackout_start, self.cfg.censorship_blackout_end, now_dt):
            self._last_yield_reason = "backup_blackout_window"
            return False, "backup_blackout_window"

        cpu_pct = self.read_container_cpu_pct()
        self._last_cpu_pct = cpu_pct
        if cpu_pct is not None:
            if self.cfg.censorship_max_cpu_pct > 0 and cpu_pct >= self.cfg.censorship_max_cpu_pct:
                self._last_yield_reason = f"high_cpu({cpu_pct:.1f}%)"
                return False, self._last_yield_reason
        else:
            load1 = read_system_load1()
            if self.cfg.censorship_max_load1 > 0 and load1 >= self.cfg.censorship_max_load1:
                self._last_yield_reason = f"high_load1({load1:.2f})"
                return False, self._last_yield_reason

        avail_mb = read_avail_memory_mb()
        self._last_avail_mem_mb = avail_mb
        if self.cfg.censorship_min_avail_mem_mb > 0 and avail_mb < self.cfg.censorship_min_avail_mem_mb:
            self._last_yield_reason = f"low_mem({avail_mb:.0f}MB)"
            return False, self._last_yield_reason

        busy, why = self._check_emby_busy()
        if busy:
            self._last_yield_reason = why
            return False, why
        self._last_yield_reason = ""
        return True, ""

    def _should_alert(self, file_key: str, reason: str, now: float) -> bool:
        prev = self.db.get_censorship_alert(file_key)
        if not prev:
            return True
        if prev.get("status") == "recovered":
            return True
        if (
            prev.get("reason") == reason
            and (now - float(prev.get("notified_at") or 0)) < self.cfg.censorship_cooldown_seconds
        ):
            return False
        return True

    def _format_grouped_message(self, events: list[dict]) -> tuple[str, str]:
        by_group = collections.defaultdict(list)
        high_cnt = 0
        for ev in events:
            by_group[ev["group_name"]].append(ev)
            if ev["reason"] in HIGH_CONFIDENCE_REASONS:
                high_cnt += 1

        total_files = len(events)
        total_groups = len(by_group)
        if high_cnt > 0:
            title = f"🔴 Emby/网盘资源确认被和谐告警（{total_groups} 部 / {total_files} 个文件）"
        else:
            title = f"🟡 Emby/网盘资源消失提醒（{total_groups} 部 / {total_files} 个文件）"

        lines = []
        for idx, (gname, items) in enumerate(sorted(by_group.items(), key=lambda x: -len(x[1]))):
            if idx >= 8:
                lines.append(f"... 另有 {total_groups - 8} 部资源异常，请查看 /_enhancer/status")
                break
            icon = "🔴" if any(it["reason"] in HIGH_CONFIDENCE_REASONS for it in items) else "🟡"
            reasons = sorted({it["reason_label"] for it in items})
            sample = items[0]
            if len(items) == 1:
                lines.append(f"{icon} 【{gname}】{sample['file_name']} — {sample['detail']}")
            else:
                lines.append(
                    f"{icon} 【{gname}】共 {len(items)} 个文件异常（{'/'.join(reasons)}），示例：{sample['file_name']}（{sample['detail']}）"
                )
        lines.append("已通过延迟二次复核确认；同一文件 24 小时内不重复提醒，补档恢复后自动解除。")
        return title, "\n".join(lines)

    def _emit_confirmed_alerts(self, alerts: list[dict], now: float) -> int:
        eligible = [ev for ev in alerts if self._should_alert(ev["file_key"], ev["reason"], now)]
        if not eligible:
            return 0
        title, body = self._format_grouped_message(eligible)
        send_res = self.notifier.send(title, body, level="warning")
        LOG.warning("Confirmed censorship alerts sent (%d files): %s", len(eligible), send_res)
        for ev in eligible:
            self.db.put_censorship_alert(
                file_key=ev["file_key"],
                group_name=ev["group_name"],
                reason=ev["reason"],
                detail=ev["detail"],
                status="alerted",
                notified_at=now,
            )
        return len(eligible)

    # ------------------------------------------------------------------
    # L1 Snapshot Ingestion (0-cost strm_sync reuse + OpenList low-rate crawl)
    # ------------------------------------------------------------------
    def _ingest_snapshot(
        self,
        scope_prefix: str,
        mount_root: str,
        tier: str,
        files_map: dict[str, dict],
        now: float,
        immediate_alert_without_reverify: bool = False,
    ) -> dict:
        """Compare a fresh L1 file map against stored baselines under scope_prefix."""
        all_bl = self.db.all_file_baselines(mount_root=mount_root or None)
        pref = scope_prefix.rstrip("/")
        baselines = {
            k: v for k, v in all_bl.items()
            if not pref or k == pref or k.startswith(pref + "/")
        }

        # Bootstrap baseline on first sight of this scope
        if not baselines:
            batch = []
            for cp, meta in files_map.items():
                sz = int(meta.get("size") or 0)
                if sz <= 0:
                    continue
                gname = extract_group_name(cp, str(meta.get("target") or ""))
                batch.append((cp, gname, sz, sz, now, "ok", mount_root, tier))
            self.db.upsert_file_baselines_bulk(batch)
            LOG.info("Censorship L1 baseline initialized for %s (%s): %d files", scope_prefix or "/", tier, len(batch))
            return {"initialized": len(batch), "pending_marked": 0, "new_alerts": 0, "recovered": 0}

        active_bl = {k: v for k, v in baselines.items() if v.get("status") == "ok"}
        missing_paths = [p for p in active_bl if p not in files_map]

        # Bulk-outage guard
        if len(active_bl) >= 50 and len(missing_paths) >= 20 and (len(missing_paths) / len(active_bl)) >= 0.20:
            outage_key = f"__bulk_outage__:{scope_prefix or 'all'}"
            if self._should_alert(outage_key, "bulk_outage", now):
                msg = (
                    f"检测到 {scope_prefix or '云盘'} 快照瞬间缺失 {len(missing_paths)}/{len(active_bl)} 个文件，"
                    f"疑似 OpenList/网盘接口临时异常，已暂停和谐误报，请检查 OpenList 状态。"
                )
                self.notifier.send("⚠️ Emby 网盘连接异常预警", msg, level="error")
                self.db.put_censorship_alert(
                    outage_key, "系统", "bulk_outage", msg, status="alerted", notified_at=now
                )
            return {"bulk_outage": True, "missing": len(missing_paths), "baseline": len(active_bl)}

        updates = []
        pending_marked = 0
        recovered = 0
        immediate_alerts = []

        for cp, meta in files_map.items():
            if int(meta.get("missing_count") or 0) > 0:
                continue
            cur_size = int(meta.get("size") or 0)
            gname = extract_group_name(cp, str(meta.get("target") or ""))
            prev = baselines.get(cp)
            if not prev:
                if cur_size > 0:
                    updates.append((cp, gname, cur_size, cur_size, now, "ok", mount_root, tier))
                continue

            base_size = int(prev.get("baseline_size") or 0)
            # Only run size-collapse check on video files (never small docs/subtitles/images)
            if is_video_path(cp) and is_size_collapsed(
                base_size,
                cur_size,
                min_baseline_mb=self.cfg.censorship_min_baseline_mb,
                max_replaced_mb=self.cfg.censorship_max_replaced_mb,
            ):
                detail = f"大小骤降 {fmt_size(base_size)} → {fmt_size(cur_size)}（疑似替换为违规提示视频）"
                updates.append((cp, gname, base_size, cur_size, now, "size_collapsed", mount_root, tier))
                if immediate_alert_without_reverify:
                    immediate_alerts.append({
                        "file_key": cp, "group_name": gname, "file_name": extract_filename(cp),
                        "reason": "size_collapsed", "reason_label": "疑似软和谐/替换提示片", "detail": detail,
                    })
                elif not prev.get("pending_reason"):
                    self.db.set_file_pending(cp, "size_collapsed", detail, now)
                    pending_marked += 1
            else:
                new_base = max(base_size, cur_size) if cur_size >= base_size * 0.8 else base_size
                updates.append((cp, gname, new_base, cur_size, now, "ok", mount_root, tier))
                if prev.get("status") != "ok" or prev.get("pending_reason"):
                    self.db.clear_file_pending(cp, new_status="ok")
                    if prev.get("status") != "ok":
                        self.db.mark_censorship_recovered(cp, now)
                        recovered += 1

        for cp in missing_paths:
            prev = active_bl[cp]
            base_size = int(prev.get("baseline_size") or 0)
            gname = prev.get("group_name") or extract_group_name(cp)
            if self._ignore_missing(cp):
                # Temporary transfer source manually cleaned by user -> mark removed silently
                updates.append((cp, gname, base_size, 0, now, "removed", mount_root, tier))
                continue
            detail = f"云盘文件已消失/下架（原大小 {fmt_size(base_size)}）"
            updates.append((cp, gname, base_size, 0, now, "missing", mount_root, tier))
            if immediate_alert_without_reverify:
                immediate_alerts.append({
                    "file_key": cp, "group_name": gname, "file_name": extract_filename(cp),
                    "reason": "missing", "reason_label": "文件消失/被下架", "detail": detail,
                })
            elif not prev.get("pending_reason"):
                self.db.set_file_pending(cp, "missing", detail, now)
                pending_marked += 1

        if updates:
            self.db.upsert_file_baselines_bulk(updates)
        # Re-apply pending markers for rows newly inserted/updated above
        for cp in missing_paths:
            if not self._ignore_missing(cp) and not immediate_alert_without_reverify:
                prev = active_bl[cp]
                if not prev.get("pending_reason"):
                    detail = f"云盘文件已消失/下架（原大小 {fmt_size(int(prev.get('baseline_size') or 0))}）"
                    self.db.set_file_pending(cp, "missing", detail, now)

        sent = self._emit_confirmed_alerts(immediate_alerts, now) if immediate_alerts else 0
        return {
            "tracked_files": len(files_map),
            "pending_marked": pending_marked,
            "new_alerts": sent,
            "recovered": recovered,
        }

    def run_strm_l1_sync(self) -> dict:
        """Zero-cost L1 check reusing strm_sync state.json."""
        state_file = Path(self.cfg.strm_sync_state_path)
        if not state_file.exists():
            return {"skipped": "state_json_missing"}
        try:
            raw = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"error": str(exc)}
        files = raw.get("files") or {}
        if not isinstance(files, dict) or not files:
            return {"skipped": "empty_snapshot"}
        sample_key = next(iter(files))
        mount_root, tier = self._tier_for_path(sample_key)
        scope = self.cfg.censorship_strm_reuse_prefix or mount_root
        # When OpenList client is not configured (e.g. standalone unit tests), keep direct alerting
        no_reverify = (self.cfg.censorship_reverify_seconds <= 0) or (not self.openlist.configured)
        return self._ingest_snapshot(
            scope_prefix=scope,
            mount_root=mount_root,
            tier=tier,
            files_map=files,
            now=time.time(),
            immediate_alert_without_reverify=no_reverify,
        )

    def crawl_mount_l1(self, mount_root: str, tier: str) -> dict:
        """Low-rate paginated directory crawl for a mount, yielding cleanly on high load."""
        if not self.openlist.configured:
            return {"skipped": "openlist_unconfigured"}
        ok, why = self.can_run_heavy_work()
        if not ok:
            return {"deferred": why}

        reuse_pref = (self.cfg.censorship_strm_reuse_prefix or "").rstrip("/")
        root_norm = mount_root.rstrip("/")
        stack = [root_norm]
        files_map: dict[str, dict] = {}
        dirs_scanned = 0

        while stack:
            if dirs_scanned > 0 and dirs_scanned % 10 == 0:
                ok, why = self.can_run_heavy_work()
                if not ok:
                    LOG.info("L1 crawl %s deferred mid-way (%s) after %d dirs", root_norm, why, dirs_scanned)
                    return {"deferred": why, "dirs_scanned": dirs_scanned}
            cur = stack.pop()
            if reuse_pref and (cur == reuse_pref or cur.startswith(reuse_pref + "/")):
                continue
            try:
                entries = self.openlist.list_dir(cur, refresh=False)
            except Exception as exc:
                LOG.warning("L1 crawl %s failed at %s: %s", root_norm, cur[-50:], exc)
                return {"error": str(exc), "dirs_scanned": dirs_scanned}
            dirs_scanned += 1
            for item in entries:
                name = str(item.get("name") or "")
                if not name or self._is_excluded(name):
                    continue
                child = f"{cur}/{name}"
                if item.get("is_dir"):
                    if reuse_pref and (child == reuse_pref or child.startswith(reuse_pref + "/")):
                        continue
                    stack.append(child)
                else:
                    files_map[child] = {"size": int(item.get("size") or 0)}
            time.sleep(0.45)

        now = time.time()
        self._last_l1_at[root_norm] = now
        self.db.set_meta(f"l1_last:{root_norm}", now)

        # If this mount has a strm_sync reuse subprefix, keep baselines scoped outside that subprefix
        if reuse_pref and reuse_pref.startswith(root_norm + "/"):
            # Upsert only non-reuse files and detect missing only among non-reuse files
            all_bl = self.db.all_file_baselines(mount_root=root_norm)
            non_reuse_bl = {k: v for k, v in all_bl.items() if not (k == reuse_pref or k.startswith(reuse_pref + "/"))}
            if not non_reuse_bl:
                batch = [
                    (cp, extract_group_name(cp), int(m["size"]), int(m["size"]), now, "ok", root_norm, tier)
                    for cp, m in files_map.items() if int(m.get("size") or 0) > 0
                ]
                self.db.upsert_file_baselines_bulk(batch)
                LOG.info("L1 non-strm baseline initialized for %s: %d files (%d dirs)", root_norm, len(batch), dirs_scanned)
                return {"mount": root_norm, "dirs": dirs_scanned, "initialized": len(batch)}
            # Compare against non_reuse_bl
            res = self._compare_custom_baselines(root_norm, tier, non_reuse_bl, files_map, now)
            res["dirs"] = dirs_scanned
            return res

        res = self._ingest_snapshot(
            scope_prefix=root_norm,
            mount_root=root_norm,
            tier=tier,
            files_map=files_map,
            now=now,
            immediate_alert_without_reverify=(self.cfg.censorship_reverify_seconds <= 0),
        )
        res["mount"] = root_norm
        res["dirs"] = dirs_scanned
        return res

    def _compare_custom_baselines(self, mount_root: str, tier: str, baselines: dict, files_map: dict, now: float) -> dict:
        active_bl = {k: v for k, v in baselines.items() if v.get("status") == "ok"}
        missing_paths = [p for p in active_bl if p not in files_map]
        if len(active_bl) >= 50 and len(missing_paths) >= 20 and (len(missing_paths) / len(active_bl)) >= 0.20:
            return {"mount": mount_root, "bulk_outage": True, "missing": len(missing_paths)}
        updates = []
        pending_marked = 0
        for cp, meta in files_map.items():
            cur_size = int(meta.get("size") or 0)
            gname = extract_group_name(cp)
            prev = baselines.get(cp)
            if not prev:
                if cur_size > 0:
                    updates.append((cp, gname, cur_size, cur_size, now, "ok", mount_root, tier))
                continue
            base_size = int(prev.get("baseline_size") or 0)
            if is_video_path(cp) and is_size_collapsed(base_size, cur_size, self.cfg.censorship_min_baseline_mb, self.cfg.censorship_max_replaced_mb):
                updates.append((cp, gname, base_size, cur_size, now, "size_collapsed", mount_root, tier))
                if not prev.get("pending_reason"):
                    self.db.set_file_pending(cp, "size_collapsed", f"大小骤降 {fmt_size(base_size)} → {fmt_size(cur_size)}", now)
                    pending_marked += 1
            else:
                updates.append((cp, gname, max(base_size, cur_size), cur_size, now, "ok", mount_root, tier))
        for cp in missing_paths:
            prev = active_bl[cp]
            base_size = int(prev.get("baseline_size") or 0)
            gname = prev.get("group_name") or extract_group_name(cp)
            if self._ignore_missing(cp):
                updates.append((cp, gname, base_size, 0, now, "removed", mount_root, tier))
            else:
                updates.append((cp, gname, base_size, 0, now, "missing", mount_root, tier))
                if not prev.get("pending_reason"):
                    self.db.set_file_pending(cp, "missing", f"云盘文件已消失/下架（原大小 {fmt_size(base_size)}）", now)
                    pending_marked += 1
        if updates:
            self.db.upsert_file_baselines_bulk(updates)
        return {"mount": mount_root, "tracked_files": len(files_map), "pending_marked": pending_marked}

    # ------------------------------------------------------------------
    # L2 Deep 512B Probe + Mandatory 15-Minute Double-Confirm
    # ------------------------------------------------------------------
    def _evaluate_probe_result(self, row: dict, probe: dict) -> tuple[str, str, str]:
        """Classify a 512B probe into ('ok'|'transient'|reason, reason_label, detail)."""
        cp = row["cloud_path"]
        base_size = int(row.get("baseline_size") or 0)
        kind = probe.get("kind") or "transient"

        if kind == "transient":
            return "transient", "", str(probe.get("detail") or "")
        if kind == "blocked":
            return "blocked", "网盘拒绝访问/疑似违规", str(probe.get("detail") or "HTTP 403/违规拦截")
        if kind == "bad_content":
            return "bad_content", "疑似替换为拦截页或损坏", str(probe.get("detail") or "文件头魔数异常")
        if kind == "missing":
            if self._ignore_missing(cp):
                return "ignored_missing", "", ""
            return "missing", "文件消失/被下架", f"直链探测 404/不存在（原大小 {fmt_size(base_size)}）"

        # Probe succeeded with HTTP 200/206: verify real CDN Content-Range size
        real_size = probe.get("real_size")
        if real_size is not None and is_video_path(cp) and is_size_collapsed(
            base_size,
            real_size,
            min_baseline_mb=self.cfg.censorship_min_baseline_mb,
            max_replaced_mb=self.cfg.censorship_max_replaced_mb,
        ):
            return (
                "size_collapsed",
                "疑似软和谐/替换提示片",
                f"CDN 真实大小骤降 {fmt_size(base_size)} → {fmt_size(real_size)}（疑似 8 秒违规提示视频）",
            )
        return "ok", "", "ok"

    def run_pending_reverify(self, limit: int = 3) -> dict:
        """Double-confirm items that have waited >= censorship_reverify_seconds (15 min)."""
        if not self.openlist.configured:
            return {"skipped": "openlist_unconfigured"}
        now = time.time()
        due = self.db.list_due_pending(now, self.cfg.censorship_reverify_seconds, limit=limit)
        if not due:
            return {"due": 0, "confirmed": 0, "cleared": 0}

        confirmed_alerts = []
        cleared = 0
        for row in due:
            cp = row["cloud_path"]
            probe = self.openlist.probe_file_512b(cp, refresh_parent=True)
            verdict, label, detail = self._evaluate_probe_result(row, probe)

            if verdict == "transient":
                # Transient network error -> wait another cycle, never false-alarm!
                LOG.info("Re-verify transient for %s: %s", cp[-50:], detail)
                continue
            if verdict == "ok":
                self.db.mark_deep_checked(cp, now, real_size=probe.get("real_size"))
                self.db.mark_censorship_recovered(cp, now)
                cleared += 1
                LOG.info("Re-verify passed (transient glitch filtered): %s", cp[-50:])
                continue
            if verdict == "ignored_missing":
                self.db.clear_file_pending(cp, deep_checked_at=now, new_status="removed")
                cleared += 1
                continue

            # Confirmed twice!
            self.db.clear_file_pending(cp, deep_checked_at=now, new_status=verdict)
            confirmed_alerts.append({
                "file_key": cp,
                "group_name": row.get("group_name") or extract_group_name(cp),
                "file_name": extract_filename(cp),
                "reason": verdict,
                "reason_label": label,
                "detail": detail,
            })

        sent = self._emit_confirmed_alerts(confirmed_alerts, now) if confirmed_alerts else 0
        return {"due": len(due), "confirmed": sent, "cleared": cleared}

    def dynamic_interval_for_tier(self, tier: str, stats: dict) -> float:
        total = max(1, int((stats.get(tier) or {}).get("total") or 1))
        hours = self.cfg.censorship_daily_cycle_hours if tier == "daily" else self.cfg.censorship_other_cycle_hours
        interval = (hours * 3600.0) / total
        return max(float(self.cfg.censorship_min_probe_interval_seconds), min(interval, 180.0))

    def next_sleep_seconds(self, default_tick: float = 10.0) -> float:
        """Compute exact wait before next L2 probe so Tier 1 stays accurately on 24h pace."""
        if not self.cfg.enable_censorship_monitor or not self.openlist.configured:
            return default_tick
        if self._last_yield_reason:
            return max(default_tick, 30.0)
        now = time.time()
        mono = time.monotonic()
        daily_win = self.cfg.censorship_daily_cycle_hours * 3600.0
        other_win = self.cfg.censorship_other_cycle_hours * 3600.0
        stats = self.db.tier_scan_stats(now, daily_window_sec=daily_win, other_window_sec=other_win)
        best = float(default_tick)
        for tier in ("daily", "cycle4d"):
            tinfo = stats.get(tier) or {}
            if tinfo.get("total", 0) > tinfo.get("checked_in_window", 0):
                iv = self.dynamic_interval_for_tier(tier, stats)
                rem = iv - (mono - self._last_deep_at[tier])
                best = min(best, max(1.0, rem))
        return best

    def run_deep_step(self) -> dict:
        """Execute at most ONE low-load deep probe step (or due re-verify) per daemon tick."""
        if not self.cfg.enable_censorship_monitor or not self.openlist.configured:
            return {"enabled": False}
        ok, why = self.can_run_heavy_work()
        if not ok:
            return {"yielded": why}

        # 1. Always prioritize due 15-min double-confirm items first
        rev = self.run_pending_reverify(limit=2)
        if rev.get("due", 0) > 0:
            return {"action": "reverify", **rev}

        now = time.time()
        mono = time.monotonic()
        daily_win = self.cfg.censorship_daily_cycle_hours * 3600.0
        other_win = self.cfg.censorship_other_cycle_hours * 3600.0
        stats = self.db.tier_scan_stats(now, daily_window_sec=daily_win, other_window_sec=other_win)

        # 2. Check if either Tier 1 (daily) or Tier 2 (cycle4d) is due for its next single-file probe
        for tier, win_sec in (("daily", daily_win), ("cycle4d", other_win)):
            interval = self.dynamic_interval_for_tier(tier, stats)
            if (mono - self._last_deep_at[tier]) < interval:
                continue
            row = self.db.next_deep_check_file(tier, stale_before=now - win_sec)
            if not row:
                self._last_deep_at[tier] = mono
                continue
            self._last_deep_at[tier] = mono
            cp = row["cloud_path"]
            probe = self.openlist.probe_file_512b(cp, refresh_parent=False)
            verdict, label, detail = self._evaluate_probe_result(row, probe)

            if verdict == "ok":
                self.db.mark_deep_checked(cp, now, real_size=probe.get("real_size"))
                return {"action": f"deep_{tier}", "result": "ok", "file": extract_filename(cp), "interval_s": round(interval, 1)}
            if verdict == "transient":
                return {"action": f"deep_{tier}", "result": "transient", "file": extract_filename(cp)}
            if verdict == "ignored_missing":
                self.db.clear_file_pending(cp, deep_checked_at=now, new_status="removed")
                return {"action": f"deep_{tier}", "result": "ignored_missing", "file": extract_filename(cp)}

            # First anomaly detected -> enter 15-min double-confirm queue (NO immediate alarm!)
            self.db.set_file_pending(cp, verdict, detail, now)
            LOG.info("L2 suspected [%s] %s (%s) -> queued for %ds double-confirm", verdict, cp[-55:], detail, self.cfg.censorship_reverify_seconds)
            return {"action": f"deep_{tier}", "result": "pending_reverify", "reason": verdict, "file": extract_filename(cp)}

        return {"action": "idle", "yield_reason": self._last_yield_reason}

    def run_cycle(self) -> dict:
        """Periodic L1 sweep: 0-cost strm_sync snapshot + daily low-rate L1 crawl of configured mounts."""
        if not self.cfg.enable_censorship_monitor:
            return {"enabled": False}
        out: dict = {"strm_l1": self.run_strm_l1_sync()}

        # Run low-rate OpenList L1 crawl once per mount every censorship_l1_refresh_hours (24h)
        if self.openlist.configured:
            now = time.time()
            l1_win = self.cfg.censorship_l1_refresh_hours * 3600.0
            mount_jobs = [(m, "daily") for m in (self.cfg.censorship_daily_mounts or [])] + [
                (m, "cycle4d") for m in (self.cfg.censorship_other_mounts or [])
            ]
            crawled = {}
            for mroot, tier in mount_jobs:
                norm = mroot.rstrip("/")
                last = self._last_l1_at.get(norm) or float(self.db.get_meta(f"l1_last:{norm}") or 0.0)
                if (now - last) >= l1_win:
                    crawled[norm] = self.crawl_mount_l1(norm, tier)
                    # At most 1 full mount L1 crawl per periodic cycle to keep server ultra-light
                    break
            if crawled:
                out["mount_l1"] = crawled

        out["tier_progress"] = self.db.tier_scan_stats(
            time.time(),
            daily_window_sec=self.cfg.censorship_daily_cycle_hours * 3600.0,
            other_window_sec=self.cfg.censorship_other_cycle_hours * 3600.0,
        )
        return out

    def report_playback_blocked(self, item_id: str, strm_url: str, error_text: str) -> bool:
        """Real-time Tier 0 hook invoked by emby-302-proxy when OpenList 302 fails with violation signals."""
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
        sent = self._emit_confirmed_alerts([{
            "file_key": cloud_path,
            "group_name": gname,
            "file_name": fname,
            "reason": "playback_blocked",
            "reason_label": "点播失效/疑似和谐",
            "detail": detail,
        }], now)
        return sent > 0
