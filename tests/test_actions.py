from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.actions import ActionExecutor
from app.config import TerminalConfig, UserProfile
from app.providers.scale.base import BodyMetricEntry
from app.providers.terminal.calendar import CalendarChange, CalendarEventSpec
from app.providers.watch.base import SleepSnapshot, SyncResult, SyncStatus, WatchPlanEntry
from app.state import StateStore


class _FakeWatch:
    def __init__(self) -> None:
        self.publish_calls = 0

    async def sync_incremental(self) -> SyncResult:
        return SyncResult(SyncStatus.OK)

    def get_today_sleep(self, today_str: str) -> SleepSnapshot | None:
        return SleepSnapshot(date=today_str, duration_min=440, hrv=62.0, readiness=84.0, rhr=51.0)

    def get_workouts_after(self, since_end_ts: int):
        return []

    def get_active_plan(self, days: int = 7, from_date: str | None = None) -> list[WatchPlanEntry]:
        return [
            WatchPlanEntry(
                date="2026-12-28", sport="running", name="Z2 轻松跑 35m", watch_synced=True
            )
        ]

    async def publish_training_plan(self) -> dict:
        self.publish_calls += 1
        return {"ok": True}


class _FakeCalendar:
    def __init__(self) -> None:
        self.fail_next = False
        self.applied: list[list[CalendarChange]] = []
        self.list_calls = 0

    def apply_changes(self, changes: list[CalendarChange]) -> dict[str, int]:
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("CalDAV HTTP 503")
        self.applied.append(changes)
        return {
            "upserted": sum(1 for c in changes if c.op == "upsert"),
            "deleted": sum(1 for c in changes if c.op == "delete"),
        }

    def list_upcoming(self, days: int = 7) -> list[CalendarEventSpec]:
        self.list_calls += 1
        return [
            CalendarEventSpec(
                marker="[ZC-PLAN:2026-12-28-1]",
                summary="🏋️胸背: 卧推80×5×5 | 划船70×4×8",
                description="[ZC-PLAN:2026-12-28-1]\n热身 40×10\n正式组 80×5×5",
                start=datetime(2026, 12, 28, 11, 0, tzinfo=UTC),
                end=datetime(2026, 12, 28, 12, 0, tzinfo=UTC),
            )
        ]


class _FakeScale:
    def sync_latest(self):
        return []

    def record_entry(self, entry: BodyMetricEntry) -> bool:
        return True

    def get_recent_entries(self, limit: int = 10) -> list[BodyMetricEntry]:
        return [
            BodyMetricEntry(date="2026-12-28", source="manual", weight_kg=74.2, body_fat_pct=18.4)
        ]


@pytest.fixture
def executor_fixture(tmp_path: Path):
    store = StateStore(tmp_path / "coach_ui.db")
    store.init_db()
    user_dir = tmp_path / "users" / "me"
    (user_dir / "memory").mkdir(parents=True)
    (user_dir / "memory" / "athlete_profile.md").write_text(
        "---\ninitialized: true\nheight_cm: 178\n"
        "current_weight_kg: 74.2\nprimary_goal: 增肌减脂\n---\n",
        encoding="utf-8",
    )
    profile = UserProfile(
        user_id="me",
        display_name="Me",
        root_dir=user_dir,
        terminal=TerminalConfig(staff_id="staff_001"),
    )
    watch = _FakeWatch()
    cal = _FakeCalendar()
    scale = _FakeScale()
    ex = ActionExecutor(
        store=store,
        users={"me": profile},
        watches={"me": watch},
        calendars={"me": cal},
        scales={"me": scale},
    )
    return ex, store, watch, cal


@pytest.mark.asyncio
async def test_approve_rejects_wrong_user_and_double_click(executor_fixture):
    ex, store, watch, cal = executor_fixture
    payload = json.dumps({"summary": "微调周四有氧", "publish_watch": True, "calendar_changes": []})
    prop = store.create_proposal("me", "微调周四有氧", payload, "card_1")

    bad = await ex.approve_proposal(prop.id, actor_staff_id="intruder_999")
    assert bad.ok is False and watch.publish_calls == 0

    ok = await ex.approve_proposal(prop.id, actor_staff_id="staff_001")
    assert ok.ok is True and watch.publish_calls == 1

    dup = await ex.approve_proposal(prop.id, actor_staff_id="staff_001")
    assert dup.ok is False and watch.publish_calls == 1


@pytest.mark.asyncio
async def test_approve_records_partial_failed_when_caldav_errors(executor_fixture):
    ex, store, watch, cal = executor_fixture
    cal.fail_next = True
    payload = json.dumps(
        {
            "summary": "改期",
            "publish_watch": True,
            "calendar_changes": [{"op": "delete", "marker": "[ZC-PLAN:2026-12-29-1]"}],
        }
    )
    prop = store.create_proposal("me", "改期", payload, "card_2")
    res = await ex.approve_proposal(prop.id, actor_staff_id="staff_001")
    assert res.ok is False
    assert store.get_proposal(prop.id).status == "partial_failed"


@pytest.mark.asyncio
async def test_dismiss_and_schedule_cache_and_profile_card(executor_fixture):
    ex, store, watch, cal = executor_fixture
    prop = store.create_proposal(
        "me", "提案", '{"summary":"提案","publish_watch":false,"calendar_changes":[]}', "c3"
    )
    res = await ex.dismiss_proposal(prop.id, actor_staff_id="staff_001")
    assert res.ok is True
    assert store.get_proposal(prop.id).status == "dismissed"

    md1 = ex.render_schedule_markdown("me")
    md2 = ex.render_schedule_markdown("me")
    assert "卧推80×5×5" in md1 and "Z2 轻松跑 35m" in md1
    assert cal.list_calls == 1  # 60s TTL cache active
    assert md1 == md2

    prof_md = ex.render_profile_markdown("me")
    assert "74.2" in prof_md and "178" in prof_md
