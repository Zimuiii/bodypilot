from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from app.actions import cleanup_expired_uploads
from app.backends import (
    CLIBackend,
    extract_proposal_block,
    resolve_backend_model,
    strip_proposal_block,
)
from app.config import GlobalSettings, UserProfile
from app.providers.scale.base import ScaleProvider
from app.providers.terminal.base import TerminalProvider
from app.providers.watch.base import SleepSnapshot, SyncStatus, WatchProvider, WorkoutRecord
from app.state import StateStore, WatcherWatermark
from app.traces import TraceRecorder, TurnTraceCollector, has_proposal_fence

logger = logging.getLogger(__name__)


def merge_workout_batches(
    workouts: list[WorkoutRecord], merge_gap_sec: int = 2700
) -> list[list[WorkoutRecord]]:
    if not workouts:
        return []
    ordered = sorted(workouts, key=lambda w: (w.start_ts, w.end_ts))
    batches: list[list[WorkoutRecord]] = [[ordered[0]]]
    for w in ordered[1:]:
        prev_end = max(item.end_ts for item in batches[-1])
        if (w.start_ts - prev_end) < merge_gap_sec:
            batches[-1].append(w)
        else:
            batches.append([w])
    return batches


class SyncWatcher:
    def __init__(
        self,
        root_dir: Path,
        settings: GlobalSettings,
        users: dict[str, UserProfile],
        store: StateStore,
        watches: dict[str, WatchProvider],
        scales: dict[str, ScaleProvider],
        backend: CLIBackend,
        terminal: TerminalProvider,
        user_locks: dict[str, asyncio.Lock],
        clock: Callable[[], float] = time.time,
        trace_recorder: TraceRecorder | None = None,
    ) -> None:
        self.root_dir = root_dir
        self.settings = settings
        self.users = users
        self.store = store
        self.watches = watches
        self.scales = scales
        self.backend = backend
        self.terminal = terminal
        self.user_locks = user_locks
        self.clock = clock
        self.trace_recorder = trace_recorder

    async def _run_proposal_turn(
        self,
        profile: UserProfile,
        prompt: str,
        tier: Literal["fast", "smart"],
        report_kind: Literal["morning", "workout"],
        card_title: str,
        today_str: str,
    ) -> Path:
        chunks: list[str] = []
        final_text = ""
        collector = TurnTraceCollector()
        model_name = resolve_backend_model(self.settings, tier)
        recorded = False
        try:
            async for ev in self.backend.stream_turn(
                prompt=prompt,
                cwd=self.root_dir,
                session_id=None,
                tier=tier,
                mode="proposal_only",
            ):
                collector.observe(ev)
                if ev.kind == "text_delta" and ev.text:
                    chunks.append(ev.text)
                elif ev.kind == "done":
                    final_text = ev.text or "".join(chunks)
                elif ev.kind == "error":
                    if self.trace_recorder is not None:
                        self.trace_recorder.record_turn(
                            profile,
                            trigger=report_kind,
                            mode="proposal_only",
                            tier=tier,
                            backend=self.settings.cli_backend,
                            model=model_name,
                            prompt=prompt,
                            collector=collector,
                            error=ev.text or "backend error",
                        )
                        recorded = True
                    raise RuntimeError(f"AI backend error during {report_kind}: {ev.text}")
        except Exception as exc:
            if not recorded and self.trace_recorder is not None:
                self.trace_recorder.record_turn(
                    profile,
                    trigger=report_kind,
                    mode="proposal_only",
                    tier=tier,
                    backend=self.settings.cli_backend,
                    model=model_name,
                    prompt=prompt,
                    collector=collector,
                    error=str(exc),
                )
            raise

        report_body = final_text.strip() or "".join(chunks).strip() or "本次分析未生成正文。"
        profile.reports_dir.mkdir(parents=True, exist_ok=True)
        report_path = profile.reports_dir / f"{today_str}-{report_kind}.md"
        if report_path.exists():
            report_path = profile.reports_dir / f"{today_str}-{report_kind}-{int(self.clock())}.md"
        report_path.write_text(report_body + "\n", encoding="utf-8")

        proposal = extract_proposal_block(report_body)
        proposal_parsed: bool | None = (
            (proposal is not None) if has_proposal_fence(report_body) else None
        )
        proposal_id: str | None = None
        superseded_tracks: tuple[str, ...] = ()
        if proposal is not None:
            record = self.store.create_proposal(
                user_id=profile.user_id,
                summary=proposal.summary,
                payload_json=proposal.raw_json,
            )
            proposal_id = record.id
            superseded_tracks = record.superseded_track_ids

        if self.trace_recorder is not None:
            self.trace_recorder.record_turn(
                profile,
                trigger=report_kind,
                mode="proposal_only",
                tier=tier,
                backend=self.settings.cli_backend,
                model=model_name,
                prompt=prompt,
                collector=collector,
                proposal_id=proposal_id,
                proposal_parsed=proposal_parsed,
            )

        card_markdown = strip_proposal_block(report_body) or report_body
        out_track_id = await self.terminal.send_proactive_card(
            user_id=profile.user_id,
            title=card_title,
            markdown=card_markdown,
            proposal_id=proposal_id,
        )
        if proposal_id and out_track_id:
            self.store.set_proposal_card_track_id(proposal_id, out_track_id)
        for old_tid in superseded_tracks:
            try:
                await self.terminal.update_card_status(old_tid, "已被更新的建议替代")
            except Exception as exc:
                logger.warning("Failed updating superseded card %s: %s", old_tid, exc)
        return report_path

    def _should_trigger_morning(
        self, sleep: SleepSnapshot, wm: WatcherWatermark, now_ts: int, tz: ZoneInfo
    ) -> bool:
        if sleep.readiness is not None or sleep.hrv is not None:
            return True
        wait_sec = self.settings.morning_wait_minutes * 60
        if wm.morning_sleep_date == sleep.date and wm.morning_sleep_first_seen_ts > 0:
            if (now_ts - wm.morning_sleep_first_seen_ts) >= wait_sec:
                return True
        now_local = datetime.fromtimestamp(now_ts, tz=tz)
        return now_local.hour >= self.settings.morning_fallback_hour

    async def _maybe_run_morning_report(
        self,
        profile: UserProfile,
        watch: WatchProvider,
        wm: WatcherWatermark,
        now_ts: int,
        tz: ZoneInfo,
        today_str: str,
    ) -> str | None:
        if wm.last_morning_report_date == today_str:
            return None
        sleep = watch.get_today_sleep(today_str)
        if sleep is None:
            return None
        if wm.morning_sleep_date != today_str:
            wm.morning_sleep_date = today_str
            wm.morning_sleep_first_seen_ts = now_ts
            self.store.save_watermark(wm)
        if not self._should_trigger_morning(sleep, wm, now_ts, tz):
            return "waiting_morning_metrics"

        missing_note = (
            "（注意：等待超时，今日 HRV 与准备度暂缺，请如实标注）"
            if sleep.hrv is None and sleep.readiness is None
            else ""
        )
        prompt = (
            f"[AUTO_MORNING_REPORT] user_id={profile.user_id}; date={today_str}; "
            f"profile={profile.athlete_profile_path}\n"
            f"今日主睡眠 {sleep.duration_min} 分钟，HRV={sleep.hrv}，"
            f"Readiness={sleep.readiness}，RHR={sleep.rhr}。{missing_note}\n"
            "请按 bodypilot-coach 技能生成精炼晨间恢复简报与今日训练提醒；"
            "若恢复偏低需要降阶，请仅起草草稿并输出 `proposal` JSON 块。"
        )
        report_path = await self._run_proposal_turn(
            profile=profile,
            prompt=prompt,
            tier="fast",
            report_kind="morning",
            card_title="🌅 晨间恢复简报与今日课表",
            today_str=today_str,
        )
        wm.last_morning_report_date = today_str
        wm.last_report_path = str(report_path)
        self.store.save_watermark(wm)
        return "morning_sent"

    async def run_user_cycle(self, user_id: str) -> str:
        profile = self.users[user_id]
        watch = self.watches[user_id]
        scale = self.scales.get(user_id)
        lock = self.user_locks.setdefault(user_id, asyncio.Lock())

        async with lock:
            now_ts = int(self.clock())
            tz = ZoneInfo(profile.timezone)
            now_local = datetime.fromtimestamp(now_ts, tz=tz)
            today_str = now_local.strftime("%Y-%m-%d")

            try:
                cleanup_expired_uploads(
                    profile.uploads_dir,
                    retention_hours=self.settings.upload_retention_hours,
                    now_ts=now_ts,
                )
            except Exception as exc:
                logger.warning("[%s] Upload cleanup failed: %s", user_id, exc)

            if self.trace_recorder is not None:
                try:
                    self.trace_recorder.cleanup_expired_traces(
                        profile.traces_dir,
                        now_ts=now_ts,
                        tz_name=profile.timezone,
                    )
                except Exception as exc:
                    logger.warning("[%s] Trace cleanup failed: %s", user_id, exc)

            sync_res = await watch.sync_incremental()
            if sync_res.status == SyncStatus.LOCKED:
                logger.info("[%s] Sync skipped: write lock busy", user_id)
                return "locked"
            if sync_res.status == SyncStatus.AUTH_EXPIRED:
                if self.store.can_send_alert(user_id, "zepp_auth_expired", now_ts):
                    await self.terminal.send_alert(
                        user_id,
                        "⚠️ Zepp 凭证已过期",
                        "检测到 Zepp 高级通道凭证失效（退出码 3）。请开启服务器按需 WebVNC "
                        "（`systemctl --user start bodypilot-vnc`），通过 SSH 端口转发打开浏览器 "
                        "30 秒重新登录 ZeppBridge 刷新 `credentials.json`。",
                    )
                    self.store.record_alert_sent(user_id, "zepp_auth_expired", now_ts)
                return "auth_expired"
            if sync_res.status == SyncStatus.ERROR:
                logger.warning("[%s] Sync error: %s", user_id, sync_res.detail)
                return "sync_error"

            if scale is not None:
                try:
                    scale.sync_latest()
                except Exception as exc:
                    logger.warning("[%s] Scale sync failed: %s", user_id, exc)

            wm = self.store.get_watermark(user_id)

            # 0) Cold-start watermark seeding: never flood historical workouts or push night morning
            if wm.last_reviewed_workout_end_ts == 0:
                existing = watch.get_workouts_after(0)
                max_existing_end = max((w.end_ts for w in existing), default=0)
                wm.last_reviewed_workout_end_ts = max(now_ts, max_existing_end)
                if (
                    now_local.hour >= self.settings.morning_fallback_hour
                    and not wm.last_morning_report_date
                ):
                    wm.last_morning_report_date = today_str
                self.store.save_watermark(wm)
                logger.info(
                    "[%s] Cold-start watermark seeded (workout_end_ts=%d, morning_date=%s)",
                    user_id,
                    wm.last_reviewed_workout_end_ts,
                    wm.last_morning_report_date or "<unset>",
                )
                return "cold_start_seeded"

            # 1) Check post-workout debounce & merge gate (per mature batch chronologically)
            workout_status: str | None = None
            new_workouts = watch.get_workouts_after(wm.last_reviewed_workout_end_ts)
            if new_workouts:
                if sync_res.details_remaining:
                    workout_status = "details_pending"
                else:
                    debounce_sec = self.settings.workout_debounce_minutes * 60
                    merge_gap_sec = self.settings.workout_merge_gap_minutes * 60
                    batches = merge_workout_batches(new_workouts, merge_gap_sec=merge_gap_sec)
                    reviewed_any = False
                    for batch in batches:
                        batch_end = max(w.end_ts for w in batch)
                        if (now_ts - batch_end) < debounce_sec:
                            if not reviewed_any:
                                workout_status = "debouncing_workout"
                            break
                        all_ids = ", ".join(w.workout_id for w in batch)
                        summary_lines = [
                            f"- `{w.workout_id}` ({w.sport}, {w.duration_min}m) {w.title}"
                            for w in batch
                        ]
                        prompt = (
                            f"[AUTO_WORKOUT_REVIEW] user_id={user_id}; "
                            f"profile={profile.athlete_profile_path}; "
                            f"body_metrics={profile.body_metrics_path}; "
                            f"strength_log={profile.strength_progression_path}\n"
                            f"检测到已完成并合并的训练记录（ID: {all_ids}）：\n"
                            + "\n".join(summary_lines)
                            + "\n请按 bodypilot-coach 技能做训练复盘、检查未来 7 天日历冲突，"
                            "仅起草草稿并输出 `proposal` JSON 块（严禁直接发布手表或写入日历）。"
                        )
                        report_path = await self._run_proposal_turn(
                            profile=profile,
                            prompt=prompt,
                            tier="smart",
                            report_kind="workout",
                            card_title="🏋️ 练后复盘与微调建议",
                            today_str=today_str,
                        )
                        wm.last_reviewed_workout_end_ts = batch_end
                        wm.last_report_path = str(report_path)
                        self.store.save_watermark(wm)
                        reviewed_any = True
                    if reviewed_any:
                        workout_status = "workout_reviewed"

            # 2) Check morning health report completeness gate (never starved by workout debounce)
            morning_status = await self._maybe_run_morning_report(
                profile=profile,
                watch=watch,
                wm=wm,
                now_ts=now_ts,
                tz=tz,
                today_str=today_str,
            )

            if workout_status == "workout_reviewed":
                return "workout_reviewed"
            if morning_status == "morning_sent":
                return "morning_sent"
            if workout_status is not None:
                return workout_status
            if morning_status is not None:
                return morning_status
            return "idle"

    async def run_all_users(self) -> dict[str, str]:
        results: dict[str, str] = {}
        for uid in self.users:
            try:
                results[uid] = await self.run_user_cycle(uid)
            except Exception as exc:
                logger.exception("[%s] Watcher cycle failed: %s", uid, exc)
                results[uid] = f"error:{exc}"
        return results
