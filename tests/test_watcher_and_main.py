from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.backends import BackendEvent
from app.config import GlobalSettings, TerminalConfig, UserProfile
from app.providers.watch.base import SleepSnapshot, SyncResult, SyncStatus, WorkoutRecord
from app.state import StateStore
from app.watcher import SyncWatcher, merge_workout_batches


class _Clock:
    def __init__(self, now: int) -> None:
        self.now = now

    def __call__(self) -> float:
        return float(self.now)


class _FakeWatch:
    def __init__(self) -> None:
        self.next_sync = SyncResult(SyncStatus.OK)
        self.today_sleep: SleepSnapshot | None = None
        self.workouts: list[WorkoutRecord] = []

    async def sync_incremental(self) -> SyncResult:
        return self.next_sync

    def get_today_sleep(self, today_str: str) -> SleepSnapshot | None:
        return self.today_sleep

    def get_workouts_after(self, since_end_ts: int) -> list[WorkoutRecord]:
        return [w for w in self.workouts if w.end_ts > since_end_ts]

    def get_active_plan(self, days: int = 7, from_date: str | None = None):
        return []

    async def publish_training_plan(self) -> dict:
        return {"ok": True}


class _FakeScale:
    def sync_latest(self):
        return []

    def record_entry(self, entry) -> bool:
        return True

    def get_recent_entries(self, limit: int = 10):
        return []


class _FakeBackend:
    def __init__(self) -> None:
        self.calls = 0
        self.last_prompt = ""
        self.last_mode = ""
        self.last_tier = ""
        self.reply_text = (
            "今日训练复盘：力量+有氧配合良好。\n"
            '```proposal\n{"summary":"周四改为轻松跑","publish_watch":true,'
            '"calendar_changes":[]}\n```'
        )

    async def stream_turn(
        self, prompt, cwd, session_id, tier, mode, attachments=None
    ) -> AsyncIterator[BackendEvent]:
        self.calls += 1
        self.last_prompt = prompt
        self.last_mode = mode
        self.last_tier = tier
        yield BackendEvent(kind="done", text=self.reply_text)


class _FakeTerminal:
    def __init__(self) -> None:
        self.proactive_cards: list[dict] = []
        self.alerts: list[dict] = []

    async def send_proactive_card(
        self, user_id: str, title: str, markdown: str, proposal_id: str | None = None
    ) -> str | None:
        tid = f"card_{len(self.proactive_cards) + 1}"
        self.proactive_cards.append(
            {"user_id": user_id, "title": title, "markdown": markdown, "proposal_id": proposal_id}
        )
        return tid

    async def send_alert(self, user_id: str, title: str, markdown: str) -> None:
        self.alerts.append({"user_id": user_id, "title": title, "markdown": markdown})

    async def update_card_status(self, out_track_id: str, status_banner: str) -> None:
        pass


@pytest.fixture
def watcher_fixture(tmp_path: Path):
    store = StateStore(tmp_path / "coach_ui.db")
    store.init_db()
    # Pre-seed past cold-start so regular workout/morning tests exercise normal cycles
    from app.state import WatcherWatermark

    store.save_watermark(WatcherWatermark(user_id="me", last_reviewed_workout_end_ts=1))
    u_dir = tmp_path / "users" / "me"
    (u_dir / "memory").mkdir(parents=True)
    (u_dir / "reports").mkdir(parents=True)
    profile = UserProfile(
        user_id="me",
        display_name="Me",
        timezone="Asia/Shanghai",
        root_dir=u_dir,
        terminal=TerminalConfig(staff_id="staff_001"),
    )
    watch = _FakeWatch()
    scale = _FakeScale()
    backend = _FakeBackend()
    terminal = _FakeTerminal()
    clock = _Clock(1798390000)
    settings = GlobalSettings(cli_backend="agy")
    watcher = SyncWatcher(
        root_dir=tmp_path,
        settings=settings,
        users={"me": profile},
        store=store,
        watches={"me": watch},
        scales={"me": scale},
        backend=backend,
        terminal=terminal,
        user_locks={"me": asyncio.Lock()},
        clock=clock,
    )
    return watcher, watch, backend, terminal, store, clock


def test_merge_workout_batches_splits_large_gaps():
    w1 = WorkoutRecord("w1", "strength", 1000, 3400, 40)
    w2 = WorkoutRecord("w2", "running", 3700, 5200, 25)  # 5m gap -> merged
    w3 = WorkoutRecord("w3", "cycling", 20000, 23600, 60)  # >45m gap -> separate
    batches = merge_workout_batches([w1, w2, w3], merge_gap_sec=2700)
    assert len(batches) == 2
    assert [w.workout_id for w in batches[0]] == ["w1", "w2"]
    assert [w.workout_id for w in batches[1]] == ["w3"]


@pytest.mark.asyncio
async def test_midnight_crossing_strength_plus_cardio_merges_and_debounces(watcher_fixture):
    watcher, watch, backend, terminal, store, clock = watcher_fixture
    tz = ZoneInfo("Asia/Shanghai")
    # Strength 23:40-00:20, Cardio 00:25-00:50 crossing midnight
    s_start = int(datetime(2026, 12, 27, 23, 40, tzinfo=tz).timestamp())
    s_end = int(datetime(2026, 12, 28, 0, 20, tzinfo=tz).timestamp())
    c_start = int(datetime(2026, 12, 28, 0, 25, tzinfo=tz).timestamp())
    c_end = int(datetime(2026, 12, 28, 0, 50, tzinfo=tz).timestamp())

    watch.workouts = [
        WorkoutRecord("w1", "strength", s_start, s_end, 40, "力量"),
        WorkoutRecord("w2", "running", c_start, c_end, 25, "跑步机"),
    ]

    clock.now = c_end + 300  # 5m after end -> still debouncing
    assert (await watcher.run_user_cycle("me")) == "debouncing_workout"
    assert backend.calls == 0

    clock.now = c_end + 1260  # 21m after end -> triggers ONE combined proposal_only review
    assert (await watcher.run_user_cycle("me")) == "workout_reviewed"
    assert backend.calls == 1
    assert backend.last_mode == "proposal_only" and backend.last_tier == "smart"
    assert "w1" in backend.last_prompt and "w2" in backend.last_prompt
    assert len(terminal.proactive_cards) == 1
    assert terminal.proactive_cards[0]["proposal_id"] is not None

    # Subsequent cycle does not re-trigger
    clock.now += 600
    assert (await watcher.run_user_cycle("me")) == "idle"


@pytest.mark.asyncio
async def test_morning_gate_waits_30m_when_hrv_missing_then_fires(watcher_fixture):
    watcher, watch, backend, terminal, store, clock = watcher_fixture
    tz = ZoneInfo("Asia/Shanghai")
    watch.today_sleep = SleepSnapshot(
        date="2026-12-28", duration_min=440, hrv=None, readiness=None, rhr=53.0
    )
    clock.now = int(datetime(2026, 12, 28, 7, 0, tzinfo=tz).timestamp())
    assert (await watcher.run_user_cycle("me")) == "waiting_morning_metrics"
    assert backend.calls == 0

    clock.now += 1860  # 31m later -> fires fallback morning report
    assert (await watcher.run_user_cycle("me")) == "morning_sent"
    assert backend.last_tier == "fast" and backend.last_mode == "proposal_only"


@pytest.mark.asyncio
async def test_auth_expired_and_locked_handling(watcher_fixture):
    watcher, watch, _, terminal, _, _ = watcher_fixture
    watch.next_sync = SyncResult(SyncStatus.LOCKED, "exit 4")
    assert (await watcher.run_user_cycle("me")) == "locked"

    watch.next_sync = SyncResult(SyncStatus.AUTH_EXPIRED, "exit 3")
    assert (await watcher.run_user_cycle("me")) == "auth_expired"
    assert (await watcher.run_user_cycle("me")) == "auth_expired"
    assert len(terminal.alerts) == 1
