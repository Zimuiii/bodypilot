from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from app.actions import ActionExecutor, cleanup_expired_uploads
from app.config import GlobalSettings, TerminalConfig, UserProfile, load_users
from app.main import CoachRuntime
from app.providers.terminal.calendar import (
    CalDAVCalendarClient,
    CalendarChange,
    CalendarEventSpec,
    normalize_plan_marker,
)
from app.state import StateStore


def _write_profile(root: Path, dirname: str, data: dict) -> Path:
    u_dir = root / "users" / dirname
    u_dir.mkdir(parents=True, exist_ok=True)
    p = u_dir / "profile.yaml"
    p.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return u_dir


def test_global_settings_rejects_invalid_intervals_and_hours():
    with pytest.raises(ValidationError):
        GlobalSettings(sync_interval_minutes=0)
    with pytest.raises(ValidationError):
        GlobalSettings(sync_interval_minutes=-5)
    with pytest.raises(ValidationError):
        GlobalSettings(workout_debounce_minutes=-1)
    with pytest.raises(ValidationError):
        GlobalSettings(workout_merge_gap_minutes=0)
    with pytest.raises(ValidationError):
        GlobalSettings(morning_wait_minutes=-1)
    with pytest.raises(ValidationError):
        GlobalSettings(morning_fallback_hour=24)
    with pytest.raises(ValidationError):
        GlobalSettings(morning_fallback_hour=-1)
    with pytest.raises(ValidationError):
        GlobalSettings(session_max_turns=0)
    with pytest.raises(ValidationError):
        GlobalSettings(upload_retention_hours=-1)

    ok = GlobalSettings(upload_retention_hours=24, morning_fallback_hour=0)
    assert ok.upload_retention_hours == 24


def test_terminal_and_user_profile_validation():
    with pytest.raises(ValidationError):
        TerminalConfig(staff_id="   ")
    with pytest.raises(ValidationError):
        TerminalConfig(staff_id="staff_001", calendar_name="   ")

    cfg = TerminalConfig(staff_id="  staff_001  ", calendar_name=" 训练计划 ")
    assert cfg.staff_id == "staff_001"
    assert cfg.calendar_name == "训练计划"

    with pytest.raises(ValidationError):
        UserProfile(
            user_id="me",
            timezone="Asia/Not_A_Real_Zone",
            terminal=TerminalConfig(staff_id="staff_001"),
        )
    with pytest.raises(ValidationError):
        UserProfile(
            user_id="../escape",
            timezone="Asia/Shanghai",
            terminal=TerminalConfig(staff_id="staff_001"),
        )
    with pytest.raises(ValidationError):
        UserProfile(
            user_id="   ",
            timezone="Asia/Shanghai",
            terminal=TerminalConfig(staff_id="staff_001"),
        )


def test_load_users_rejects_duplicate_user_id_and_duplicate_staff_id(tmp_path: Path):
    base_a = {
        "user_id": "alice",
        "timezone": "Asia/Shanghai",
        "terminal": {"kind": "dingtalk", "staff_id": "staff_shared"},
    }
    base_b = {
        "user_id": "bob",
        "timezone": "Asia/Shanghai",
        "terminal": {"kind": "dingtalk", "staff_id": "staff_shared"},
    }
    _write_profile(tmp_path, "a", base_a)
    _write_profile(tmp_path, "b", base_b)
    with pytest.raises(ValueError, match="staff_id"):
        load_users(tmp_path)

    # Now distinct staff_id but duplicate user_id across two folders
    dup_root = tmp_path / "dup_uid"
    _write_profile(
        dup_root,
        "folder1",
        {"user_id": "me", "terminal": {"kind": "dingtalk", "staff_id": "s1"}},
    )
    _write_profile(
        dup_root,
        "folder2",
        {"user_id": "me", "terminal": {"kind": "dingtalk", "staff_id": "s2"}},
    )
    with pytest.raises(ValueError, match="user_id"):
        load_users(dup_root)


@pytest.mark.parametrize("scale_kind", ["mijia_scale", "apple_health_scale"])
def test_runtime_from_root_dispatches_scale_kind_and_rejects_phase2(
    tmp_path: Path, scale_kind: str
):
    _write_profile(
        tmp_path,
        "me",
        {
            "user_id": "me",
            "timezone": "Asia/Shanghai",
            "terminal": {"kind": "dingtalk", "staff_id": "staff_001"},
            "watch": {"kind": "zepp"},
            "scale": {"kind": scale_kind},
        },
    )
    with pytest.raises(NotImplementedError, match=scale_kind):
        CoachRuntime.from_root(tmp_path)


def test_plan_marker_normalization_and_strict_validation():
    assert normalize_plan_marker("[BP-PLAN:2026-12-30-1]") == "[BP-PLAN:2026-12-30-1]"
    assert normalize_plan_marker("[ZC-PLAN:2026-12-30-2]") == "[ZC-PLAN:2026-12-30-2]"
    assert normalize_plan_marker("  BP-PLAN:2026-12-30-1  ") == "[BP-PLAN:2026-12-30-1]"
    assert normalize_plan_marker("ZC-PLAN:2026-12-30-a_1") == "[ZC-PLAN:2026-12-30-a_1]"

    for bad in (
        "",
        "   ",
        "2026-12-30-1",
        "PLAN:2026-12-30-1",
        "[BP-PLAN:]",
        "[BP-PLAN:2026-12-30 1]",
        "[BP-PLAN:2026-12-30-1] trailing",
        "[BP-PLAN:2026-12-30-1]\ninjected",
        "[[BP-PLAN:2026-12-30-1]]",
    ):
        with pytest.raises(ValueError):
            normalize_plan_marker(bad)


def test_calendar_spec_and_change_enforce_canonical_marker():
    from datetime import UTC, datetime

    t0 = datetime(2026, 12, 30, 11, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)

    # Empty marker stays allowed for unmanaged read-only calendar events
    unmanaged = CalendarEventSpec(marker="", summary="开会", description="", start=t0, end=t1)
    assert unmanaged.marker == ""

    # Bare marker normalizes automatically
    spec = CalendarEventSpec(
        marker="BP-PLAN:2026-12-30-1",
        summary="力量",
        description="卧推",
        start=t0,
        end=t1,
    )
    assert spec.marker == "[BP-PLAN:2026-12-30-1]"

    with pytest.raises(ValueError):
        CalendarEventSpec(marker="bad-marker", summary="x", description="", start=t0, end=t1)

    ch = CalendarChange(op="upsert", marker="BP-PLAN:2026-12-30-1", event=spec)
    assert ch.marker == "[BP-PLAN:2026-12-30-1]"

    with pytest.raises(ValueError):
        CalendarChange(op="upsert", marker="[BP-PLAN:2026-12-30-1]", event=None)

    with pytest.raises(ValueError):
        CalendarChange(op="upsert", marker="[BP-PLAN:2026-12-30-2]", event=spec)

    # upsert_event rejects unmanaged empty marker before touching server
    client = CalDAVCalendarClient("https://example.com", "u", "p", "训练计划")
    with pytest.raises(ValueError):
        client.upsert_event(unmanaged)
    with pytest.raises(ValueError):
        client.delete_by_marker("invalid")


@pytest.mark.asyncio
async def test_action_executor_normalizes_marker_and_rejects_bad_marker_or_time_range(
    tmp_path: Path,
):
    import json

    store = StateStore(tmp_path / "ui.db")
    store.init_db()
    u_dir = tmp_path / "users" / "me"
    (u_dir / "memory").mkdir(parents=True)
    profile = UserProfile(
        user_id="me", root_dir=u_dir, terminal=TerminalConfig(staff_id="staff_001")
    )

    class _Watch:
        publish_calls = 0

        async def publish_training_plan(self):
            self.publish_calls += 1
            return {"ok": True}

    class _Cal:
        def __init__(self):
            self.applied: list[list[CalendarChange]] = []

        def apply_changes(self, changes: list[CalendarChange]):
            self.applied.append(changes)
            return {"upserted": len(changes), "deleted": 0}

    watch = _Watch()
    cal = _Cal()
    ex = ActionExecutor(store, {"me": profile}, {"me": watch}, {"me": cal}, {})

    # 1) Invalid marker rejected BEFORE watch publish
    p_bad_marker = store.create_proposal(
        "me",
        "bad marker",
        json.dumps(
            {
                "summary": "bad marker",
                "publish_watch": True,
                "calendar_changes": [{"op": "delete", "marker": "invalid-marker"}],
            }
        ),
    )
    r1 = await ex.approve_proposal(p_bad_marker.id, actor_staff_id="staff_001")
    assert r1.ok is False and watch.publish_calls == 0

    # 2) end <= start rejected BEFORE watch publish
    p_bad_range = store.create_proposal(
        "me",
        "bad range",
        json.dumps(
            {
                "summary": "bad range",
                "publish_watch": True,
                "calendar_changes": [
                    {
                        "op": "upsert",
                        "marker": "[BP-PLAN:2026-12-30-1]",
                        "summary": "力量",
                        "start": "2026-12-30T20:00:00+08:00",
                        "end": "2026-12-30T19:00:00+08:00",
                    }
                ],
            }
        ),
    )
    r2 = await ex.approve_proposal(p_bad_range.id, actor_staff_id="staff_001")
    assert r2.ok is False and watch.publish_calls == 0

    # 3) Negative alarm rejected BEFORE watch publish
    p_bad_alarm = store.create_proposal(
        "me",
        "bad alarm",
        json.dumps(
            {
                "summary": "bad alarm",
                "publish_watch": True,
                "calendar_changes": [
                    {
                        "op": "upsert",
                        "marker": "[BP-PLAN:2026-12-30-1]",
                        "summary": "力量",
                        "start": "2026-12-30T19:00:00+08:00",
                        "end": "2026-12-30T20:00:00+08:00",
                        "alarm_minutes_before": -10,
                    }
                ],
            }
        ),
    )
    r3 = await ex.approve_proposal(p_bad_alarm.id, actor_staff_id="staff_001")
    assert r3.ok is False and watch.publish_calls == 0

    # 4) Bare marker normalizes cleanly and succeeds
    p_ok = store.create_proposal(
        "me",
        "good normalized",
        json.dumps(
            {
                "summary": "good normalized",
                "publish_watch": False,
                "calendar_changes": [
                    {
                        "op": "upsert",
                        "marker": "BP-PLAN:2026-12-30-1",
                        "summary": "力量",
                        "start": "2026-12-30T19:00:00+08:00",
                        "end": "2026-12-30T20:00:00+08:00",
                    }
                ],
            }
        ),
    )
    r4 = await ex.approve_proposal(p_ok.id, actor_staff_id="staff_001")
    assert r4.ok is True
    assert cal.applied[-1][0].marker == "[BP-PLAN:2026-12-30-1]"
    assert cal.applied[-1][0].event is not None
    assert cal.applied[-1][0].event.marker == "[BP-PLAN:2026-12-30-1]"


def test_cleanup_expired_uploads_prunes_only_old_upload_files(tmp_path: Path):
    import os

    uploads = tmp_path / "uploads"
    uploads.mkdir()
    now_ts = 1_800_000_000.0
    old_mtime = now_ts - 25 * 3600
    fresh_mtime = now_ts - 2 * 3600

    old_img = uploads / "upload_100_0_aaa.png"
    old_part = uploads / "upload_101_0_bbb.part"
    fresh_img = uploads / "upload_200_0_ccc.jpg"
    user_file = uploads / "manual_inbody.png"
    subdir = uploads / "upload_dir"
    subdir.mkdir()
    target_outside = tmp_path / "outside.png"
    target_outside.write_bytes(b"secret")
    symlink_img = uploads / "upload_999_link.png"
    symlink_img.symlink_to(target_outside)

    for f, mt in (
        (old_img, old_mtime),
        (old_part, old_mtime),
        (fresh_img, fresh_mtime),
        (user_file, old_mtime),
    ):
        f.write_bytes(b"data")
        os.utime(f, (mt, mt))

    # retention_hours=0 disables cleanup
    assert cleanup_expired_uploads(uploads, retention_hours=0, now_ts=now_ts) == 0
    assert old_img.exists()

    removed = cleanup_expired_uploads(uploads, retention_hours=24, now_ts=now_ts)
    assert removed == 2
    assert not old_img.exists()
    assert not old_part.exists()
    assert fresh_img.exists()
    assert user_file.exists()
    assert subdir.is_dir()
    assert symlink_img.is_symlink() and target_outside.exists()


@pytest.mark.asyncio
async def test_watcher_cycle_cleans_expired_uploads_and_multimage_failure_no_leak(tmp_path: Path):
    import asyncio
    import os
    from collections.abc import AsyncIterator

    from app.backends import BackendEvent
    from app.providers.terminal.dingtalk import DingTalkStreamTerminal
    from app.providers.watch.base import SyncResult, SyncStatus
    from app.state import WatcherWatermark
    from app.watcher import SyncWatcher

    store = StateStore(tmp_path / "ui.db")
    store.init_db()
    store.save_watermark(WatcherWatermark(user_id="me", last_reviewed_workout_end_ts=1))
    u_dir = tmp_path / "users" / "me"
    (u_dir / "memory").mkdir(parents=True)
    (u_dir / "memory" / "athlete_profile.md").write_text("---\ninitialized: true\n---\n", "utf-8")
    (u_dir / "uploads").mkdir(parents=True)
    profile = UserProfile(
        user_id="me", root_dir=u_dir, terminal=TerminalConfig(staff_id="staff_001")
    )

    now_ts = 1_800_000_000.0
    stale = profile.uploads_dir / "upload_old_0_abc.png"
    stale.write_bytes(b"old")
    os.utime(stale, (now_ts - 30 * 3600, now_ts - 30 * 3600))

    class _IdleWatch:
        async def sync_incremental(self):
            return SyncResult(SyncStatus.OK)

        def get_today_sleep(self, d):
            return None

        def get_workouts_after(self, ts):
            return []

        def get_active_plan(self, days=7, from_date=None):
            return []

        async def publish_training_plan(self):
            return {"ok": True}

    class _NoopBackend:
        async def stream_turn(self, *a, **kw) -> AsyncIterator[BackendEvent]:
            yield BackendEvent(kind="done", text="ok")

    class _NoopTerminal:
        async def send_proactive_card(self, *a, **kw):
            return None

        async def send_alert(self, *a, **kw):
            pass

        async def update_card_status(self, *a, **kw):
            pass

    watcher = SyncWatcher(
        tmp_path,
        GlobalSettings(upload_retention_hours=24),
        {"me": profile},
        store,
        {"me": _IdleWatch()},
        {},
        _NoopBackend(),
        _NoopTerminal(),
        {"me": asyncio.Lock()},
        clock=lambda: now_ts,
    )
    assert (await watcher.run_user_cycle("me")) == "idle"
    assert not stale.exists()

    # Multi-image richText where 2nd download fails must unlink the 1st downloaded file
    class _PartialFailAPI:
        def __init__(self):
            self.calls = 0
            self.sent: list[str] = []

        async def send_oto_markdown(self, staff_id, title, markdown):
            self.sent.append(markdown)

        async def create_and_deliver_card(self, *a, **kw):
            return "t1"

        async def stream_card_update(self, *a, **kw):
            pass

        async def update_card_status(self, *a, **kw):
            pass

        async def download_robot_media(self, download_code: str, dest: Path, max_bytes=10_485_760):
            self.calls += 1
            if self.calls == 1:
                dest.parent.mkdir(parents=True, exist_ok=True)
                out = dest.with_suffix(".png")
                out.write_bytes(b"\x89PNG\r\n\x1a\n1")
                return out
            raise RuntimeError("second image failed")

    class _DummyActions:
        async def approve_proposal(self, pid, actor_staff_id): ...
        async def dismiss_proposal(self, pid, actor_staff_id): ...
        def mark_latest_approved_from_chat(self, uid):
            return None

        def render_schedule_markdown(self, uid):
            return ""

        def render_profile_markdown(self, uid):
            return ""

    api = _PartialFailAPI()
    term = DingTalkStreamTerminal(
        tmp_path, GlobalSettings(), {"me": profile}, store, _NoopBackend(), _DummyActions(), api
    )
    await term.handle_chat_message(
        staff_id="staff_001",
        text="两张体脂图",
        image_download_codes=["c1", "c2"],
    )
    assert any("图片下载失败" in m for m in api.sent)
    assert list(profile.uploads_dir.glob("upload_*")) == []
