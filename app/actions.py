from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import yaml

from app.config import UserProfile
from app.providers.scale.base import ScaleProvider
from app.providers.terminal.calendar import (
    CalDAVCalendarClient,
    CalendarChange,
    CalendarEventSpec,
    normalize_plan_marker,
)
from app.providers.watch.base import WatchProvider
from app.state import StateStore
from app.traces import TraceRecorder

logger = logging.getLogger(__name__)


@dataclass
class ActionResult:
    ok: bool
    status: str
    message: str


def _parse_iso_dt(value: str, tz_name: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(tz_name))
    return dt


def _parse_calendar_changes(raw_changes: Any, tz_name: str) -> list[CalendarChange]:
    if not isinstance(raw_changes, list):
        raise ValueError("calendar_changes must be a list")
    changes: list[CalendarChange] = []
    for idx, item in enumerate(raw_changes):
        if not isinstance(item, dict):
            raise ValueError(f"calendar_changes[{idx}] must be an object")
        op = str(item.get("op") or "").strip().lower()
        raw_marker = str(item.get("marker") or "").strip()
        if not raw_marker:
            raise ValueError(f"calendar_changes[{idx}] missing required marker")
        marker = normalize_plan_marker(raw_marker)
        if op == "delete":
            changes.append(CalendarChange(op="delete", marker=marker))
        elif op == "upsert":
            if not item.get("start") or not item.get("end"):
                raise ValueError(f"calendar_changes[{idx}] upsert requires start and end")
            start_dt = _parse_iso_dt(str(item["start"]), tz_name)
            end_dt = _parse_iso_dt(str(item["end"]), tz_name)
            if end_dt <= start_dt:
                raise ValueError(f"calendar_changes[{idx}] end must be after start")
            raw_alarm = item.get("alarm_minutes_before")
            alarm_min = 30 if raw_alarm is None else int(raw_alarm)
            if alarm_min < 0:
                raise ValueError(f"calendar_changes[{idx}] alarm_minutes_before must be >= 0")
            spec = CalendarEventSpec(
                marker=marker,
                summary=str(item.get("summary") or "🏋️ 训练计划"),
                description=str(item.get("description") or ""),
                start=start_dt,
                end=end_dt,
                alarm_minutes_before=alarm_min,
            )
            changes.append(CalendarChange(op="upsert", marker=marker, event=spec))
        else:
            raise ValueError(
                f"calendar_changes[{idx}] unsupported op '{op}' (expected 'upsert' or 'delete')"
            )
    return changes


def cleanup_expired_uploads(
    uploads_dir: Path,
    retention_hours: int = 24,
    now_ts: float | None = None,
) -> int:
    if retention_hours <= 0 or not uploads_dir.is_dir():
        return 0
    cutoff = (now_ts if now_ts is not None else time.time()) - retention_hours * 3600
    removed = 0
    for entry in uploads_dir.iterdir():
        if not entry.name.startswith("upload_"):
            continue
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            if entry.stat().st_mtime < cutoff:
                entry.unlink()
                removed += 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning("Failed removing expired upload %s: %s", entry, exc)
    return removed


def read_athlete_frontmatter(profile: UserProfile) -> dict[str, Any]:
    path = profile.athlete_profile_path
    if not path.is_file():
        return {"initialized": False}
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return {"initialized": False}
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {"initialized": False}
    try:
        parsed = yaml.safe_load(parts[1]) or {}
        return parsed if isinstance(parsed, dict) else {"initialized": False}
    except yaml.YAMLError:
        return {"initialized": False}


class ActionExecutor:
    def __init__(
        self,
        store: StateStore,
        users: dict[str, UserProfile],
        watches: dict[str, WatchProvider],
        calendars: dict[str, CalDAVCalendarClient],
        scales: dict[str, ScaleProvider],
        user_locks: dict[str, asyncio.Lock] | None = None,
        cache_ttl_sec: float = 60.0,
        trace_recorder: TraceRecorder | None = None,
    ) -> None:
        self.store = store
        self.users = users
        self.watches = watches
        self.calendars = calendars
        self.scales = scales
        self.user_locks = (
            user_locks if user_locks is not None else {uid: asyncio.Lock() for uid in users}
        )
        self.cache_ttl_sec = cache_ttl_sec
        self.trace_recorder = trace_recorder
        self._schedule_cache: dict[str, tuple[float, str]] = {}

    def _record_outcome(
        self,
        user_id: str,
        proposal_id: str,
        status: Literal["approved", "dismissed", "partial_failed"],
        source: Literal["card", "chat"],
        detail: str,
    ) -> None:
        if self.trace_recorder is None:
            return
        profile = self.users.get(user_id)
        if profile is None:
            return
        self.trace_recorder.record_proposal_outcome(
            profile,
            proposal_id=proposal_id,
            status=status,
            source=source,
            detail=detail,
        )

    def invalidate_schedule_cache(self, user_id: str) -> None:
        self._schedule_cache.pop(user_id, None)

    def _authorize(
        self, proposal_id: str, actor_staff_id: str
    ) -> tuple[str | None, ActionResult | None]:
        prop = self.store.get_proposal(proposal_id)
        if prop is None:
            return None, ActionResult(False, "not_found", "未找到该训练提案。")
        user = self.users.get(prop.user_id)
        if user is None or user.terminal.staff_id != actor_staff_id:
            return None, ActionResult(False, "forbidden", "无权操作其他成员的训练提案。")
        return prop.user_id, None

    async def approve_proposal(self, proposal_id: str, actor_staff_id: str) -> ActionResult:
        user_id, err = self._authorize(proposal_id, actor_staff_id)
        if err is not None or user_id is None:
            return err or ActionResult(False, "forbidden", "未授权操作。")

        lock = self.user_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            claimed = self.store.claim_proposal_for_publish(proposal_id, user_id)
            if claimed is None:
                return ActionResult(False, "stale", "该提案已处理、已过期或已被更新的提案替代。")

            try:
                payload = json.loads(claimed.payload_json)
                if not isinstance(payload, dict):
                    raise ValueError("Proposal payload must be a JSON object")
                publish_watch = bool(payload.get("publish_watch", False))
                raw_changes = payload.get("calendar_changes")
                if raw_changes is None:
                    raw_changes = []
                cal_changes = _parse_calendar_changes(raw_changes, self.users[user_id].timezone)
            except (json.JSONDecodeError, ValueError, TypeError) as exc:
                self.store.finish_proposal(claimed.id, "partial_failed", f"validation: {exc}")
                fail_msg = f"提案参数校验失败（未改动手表与日历）：{exc}"
                self._record_outcome(user_id, claimed.id, "partial_failed", "card", fail_msg)
                return ActionResult(False, "partial_failed", fail_msg)

            watch_published = False
            try:
                if publish_watch:
                    watch = self.watches[user_id]
                    await watch.publish_training_plan()
                    watch_published = True
            except Exception as exc:
                self.store.finish_proposal(claimed.id, "partial_failed", f"watch: {exc}")
                fail_msg = f"手表课表发布失败：{exc}"
                self._record_outcome(user_id, claimed.id, "partial_failed", "card", fail_msg)
                return ActionResult(False, "partial_failed", fail_msg)

            try:
                if cal_changes:
                    cal = self.calendars[user_id]
                    await asyncio.to_thread(cal.apply_changes, cal_changes)
            except Exception as exc:
                err_msg = f"caldav(watch_ok={watch_published}): {exc}"
                self.store.finish_proposal(claimed.id, "partial_failed", err_msg)
                self.invalidate_schedule_cache(user_id)
                fail_msg = (
                    f"手表已更新但手机日历同步失败：{exc}"
                    if watch_published
                    else f"手机日历同步失败：{exc}"
                )
                self._record_outcome(user_id, claimed.id, "partial_failed", "card", fail_msg)
                return ActionResult(False, "partial_failed", fail_msg)

            self.store.finish_proposal(claimed.id, "approved")
            self.invalidate_schedule_cache(user_id)
            ok_msg = "✅ 已同步手表与手机日历。"
            self._record_outcome(user_id, claimed.id, "approved", "card", ok_msg)
            return ActionResult(True, "approved", ok_msg)

    async def dismiss_proposal(self, proposal_id: str, actor_staff_id: str) -> ActionResult:
        user_id, err = self._authorize(proposal_id, actor_staff_id)
        if err is not None or user_id is None:
            return err or ActionResult(False, "forbidden", "未授权操作。")

        lock = self.user_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            claimed = self.store.claim_proposal_for_publish(proposal_id, user_id)
            if claimed is None:
                return ActionResult(False, "stale", "该提案已处理、已过期或已被替代。")
            self.store.finish_proposal(claimed.id, "dismissed")
            msg = "已保留复盘记录，未改动当前课表。"
            self._record_outcome(user_id, claimed.id, "dismissed", "card", msg)
            return ActionResult(True, "dismissed", msg)

    def mark_latest_approved_from_chat(self, user_id: str) -> str | None:
        res = self.store.approve_latest_pending_from_chat_record(user_id)
        self.invalidate_schedule_cache(user_id)
        if res is None:
            return None
        prop_id, track = res
        self._record_outcome(user_id, prop_id, "approved", "chat", "已通过对话确认同步")
        return track

    def render_schedule_markdown(self, user_id: str) -> str:
        now = time.monotonic()
        cached = self._schedule_cache.get(user_id)
        if cached is not None and (now - cached[0]) < self.cache_ttl_sec:
            return cached[1]

        profile = self.users[user_id]
        tz = ZoneInfo(profile.timezone)
        today_str = datetime.now(tz).strftime("%Y-%m-%d")

        lines = [f"### 📅 今日与未来 7 天训练课表（{today_str}）"]

        watch = self.watches.get(user_id)
        if watch is not None:
            try:
                sleep = watch.get_today_sleep(today_str)
                if sleep is not None:
                    hrv_s = f"{sleep.hrv:.0f}ms" if sleep.hrv is not None else "--"
                    rdy_s = f"{sleep.readiness:.0f}" if sleep.readiness is not None else "--"
                    lines.append(
                        f"> 睡眠 {sleep.duration_min}m | 夜间 HRV {hrv_s} | 准备度 {rdy_s}"
                    )

                plans = watch.get_active_plan(days=7, from_date=today_str)
                if plans:
                    lines.append("\n**⌚ 手表与本地周计划**")
                    for p in plans:
                        badge = "手表跟练" if p.watch_synced else "日历/聊天跟练"
                        lines.append(f"- `{p.date}` [{badge}] {p.name} ({p.sport})")
            except sqlite3.Error as exc:
                logger.warning(
                    "[%s] Watch SQLite read failed during schedule card: %s", user_id, exc
                )
                lines.append("\n> 手表本地库暂时忙碌，稍后重试。")

        cal = self.calendars.get(user_id)
        if cal is not None:
            try:
                events = cal.list_upcoming(days=7)
                if events:
                    lines.append("\n**📱 手机日历详情（含力量处方）**")
                    for ev in events:
                        dt_local = ev.start.astimezone(tz)
                        desc_lines = [
                            ln.strip()
                            for ln in ev.description.splitlines()
                            if ln.strip()
                            and not ln.strip().startswith("[ZC-PLAN:")
                            and not ln.strip().startswith("[BP-PLAN:")
                        ]
                        detail_preview = " / ".join(desc_lines[:3])
                        suffix = f"\n  - {detail_preview}" if detail_preview else ""
                        lines.append(
                            f"- `{dt_local.strftime('%m-%d %H:%M')}` **{ev.summary}**{suffix}"
                        )
            except Exception as exc:
                lines.append(f"\n> 日历实时读取失败：{exc}")

        if len(lines) == 1:
            lines.append("当前暂无已排训练计划，直接在钉钉告诉我你的目标即可生成本周方案。")

        rendered = "\n".join(lines)
        self._schedule_cache[user_id] = (now, rendered)
        return rendered

    async def render_schedule_markdown_async(self, user_id: str) -> str:
        return await asyncio.to_thread(self.render_schedule_markdown, user_id)

    def render_profile_markdown(self, user_id: str) -> str:
        profile = self.users[user_id]
        fm = read_athlete_frontmatter(profile)
        lines = [f"### 👤 个人训练档案（{profile.display_name or user_id}）"]
        lines.append(
            f"- 建档状态：{'已完成' if fm.get('initialized') else '待初始化（发任意消息引导建档）'}"
        )
        lines.append(
            f"- 身高：{fm.get('height_cm') or '--'} cm | 目标：{fm.get('primary_goal') or '待定'}"
        )
        lines.append(f"- 穿戴组合：{profile.watch.model} / 秤：{profile.scale.kind}")

        scale = self.scales.get(user_id)
        if scale is not None:
            entries = scale.get_recent_entries(limit=5)
            if entries:
                lines.append("\n**⚖️ 最近体测趋势**")
                for e in reversed(entries):
                    bf = f" | 体脂 {e.body_fat_pct}%" if e.body_fat_pct is not None else ""
                    ms = f" | 肌肉 {e.muscle_kg}kg" if e.muscle_kg is not None else ""
                    lines.append(f"- `{e.date}` ({e.source}): **{e.weight_kg}kg**{bf}{ms}")
        return "\n".join(lines)
