from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.actions import ActionExecutor
from app.backends import BackendEvent
from app.config import GlobalSettings, TerminalConfig, UserProfile
from app.providers.terminal.dingtalk import DingTalkStreamTerminal
from app.providers.watch.base import SleepSnapshot, SyncResult, SyncStatus, WorkoutRecord
from app.state import StateStore, WatcherWatermark
from app.traces import TraceRecorder
from app.watcher import SyncWatcher


class _FakeWatch:
    def __init__(self) -> None:
        self.today_sleep: SleepSnapshot | None = None
        self.workouts: list[WorkoutRecord] = []
        self.fail_publish = False

    async def sync_incremental(self) -> SyncResult:
        return SyncResult(SyncStatus.OK)

    def get_today_sleep(self, today_str: str) -> SleepSnapshot | None:
        return self.today_sleep

    def get_workouts_after(self, since_end_ts: int) -> list[WorkoutRecord]:
        return [w for w in self.workouts if w.end_ts > since_end_ts]

    def get_active_plan(self, days: int = 7, from_date: str | None = None):
        return []

    async def publish_training_plan(self) -> dict[str, Any]:
        if self.fail_publish:
            raise RuntimeError("watch api 500")
        return {"ok": True}


class _FakeCalendar:
    def __init__(self) -> None:
        self.fail_apply = False

    def apply_changes(self, changes) -> dict[str, int]:
        if self.fail_apply:
            raise RuntimeError("CalDAV 503")
        return {"upserted": len(changes), "deleted": 0}

    def list_upcoming(self, days: int = 7):
        return []


class _FakeScale:
    def sync_latest(self):
        return []

    def record_entry(self, entry) -> bool:
        return True

    def get_recent_entries(self, limit: int = 10):
        return []


class _FakeWatcherTerminal:
    def __init__(self) -> None:
        self.cards: list[dict[str, Any]] = []

    async def send_proactive_card(
        self, user_id: str, title: str, markdown: str, proposal_id: str | None = None
    ) -> str | None:
        tid = f"card_{len(self.cards) + 1}"
        self.cards.append({"title": title, "markdown": markdown, "proposal_id": proposal_id})
        return tid

    async def send_alert(self, user_id: str, title: str, markdown: str) -> None:
        pass

    async def update_card_status(self, out_track_id: str, status_banner: str) -> None:
        pass


class _ScriptedBackend:
    def __init__(
        self, events: list[BackendEvent] | None = None, raise_exc: Exception | None = None
    ) -> None:
        self.events = events or []
        self.raise_exc = raise_exc

    async def stream_turn(
        self, prompt, cwd, session_id, tier, mode, attachments=None
    ) -> AsyncIterator[BackendEvent]:
        for ev in self.events:
            yield ev
        if self.raise_exc is not None:
            raise self.raise_exc


class _FakeDingTalkAPI:
    def __init__(self) -> None:
        self.final_updates: list[str] = []
        self.sent_texts: list[str] = []

    async def send_oto_markdown(self, staff_id: str, title: str, markdown: str) -> None:
        self.sent_texts.append(markdown)

    async def create_and_deliver_card(
        self,
        staff_id: str,
        title: str,
        markdown: str,
        proposal_id: str | None = None,
        streaming: bool = False,
    ) -> str:
        return "track_1"

    async def stream_card_update(
        self,
        out_track_id: str,
        content: str,
        is_finalize: bool = False,
        is_error: bool = False,
    ) -> None:
        if is_finalize:
            self.final_updates.append(content)

    async def update_card_status(self, out_track_id: str, status_banner: str) -> None:
        pass

    async def download_robot_media(
        self, download_code: str, dest: Path, max_bytes: int = 10_485_760
    ) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        final = dest.with_suffix(".jpg")
        final.write_bytes(b"img")
        return final


def _make_user(tmp_path: Path) -> UserProfile:
    u_dir = tmp_path / "users" / "me"
    (u_dir / "memory").mkdir(parents=True, exist_ok=True)
    (u_dir / "memory" / "athlete_profile.md").write_text(
        "---\ninitialized: true\n---\n", encoding="utf-8"
    )
    return UserProfile(
        user_id="me",
        timezone="Asia/Shanghai",
        root_dir=u_dir,
        terminal=TerminalConfig(staff_id="staff_001"),
    )


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


@pytest.mark.asyncio
async def test_watcher_records_workout_turn_with_proposal_and_cleanup(tmp_path: Path):
    tz = ZoneInfo("Asia/Shanghai")
    now_ts = int(datetime(2026, 12, 28, 21, 0, 0, tzinfo=tz).timestamp())
    profile = _make_user(tmp_path)
    profile.traces_dir.mkdir(parents=True, exist_ok=True)
    stale_trace = profile.traces_dir / "2026-11-10.jsonl"
    stale_trace.write_text("{}\n", encoding="utf-8")

    store = StateStore(tmp_path / "state" / "bodypilot.db")
    store.init_db()
    store.save_watermark(
        WatcherWatermark(
            user_id="me",
            last_reviewed_workout_end_ts=now_ts - 7200,
            last_morning_report_date="2026-12-28",
        )
    )
    watch = _FakeWatch()
    watch.workouts = [
        WorkoutRecord(
            workout_id="w_1",
            sport="strength",
            title="胸背力量",
            start_ts=now_ts - 5400,
            end_ts=now_ts - 2400,
            duration_min=50,
        )
    ]
    reply = (
        "今日力量完成度优秀。\n"
        '```proposal\n{"summary":"周四轻松跑30m","publish_watch":true,"calendar_changes":[]}\n```'
    )
    backend = _ScriptedBackend(
        events=[
            BackendEvent(
                kind="tool_call",
                tool_name="zeppbridge/get_strength_progress",
                raw={"parameters": {"days": 28}},
            ),
            BackendEvent(
                kind="tool_result",
                tool_name="zeppbridge/get_strength_progress",
                tool_ok=True,
            ),
            BackendEvent(
                kind="done",
                text=reply,
                raw={"usage": {"input_tokens": 9000, "output_tokens": 300}},
            ),
        ]
    )
    recorder = TraceRecorder(tmp_path, enabled=True, retention_days=30, clock=lambda: float(now_ts))
    watcher = SyncWatcher(
        root_dir=tmp_path,
        settings=GlobalSettings(_env_file=None, cli_backend="agy"),
        users={"me": profile},
        store=store,
        watches={"me": watch},
        scales={"me": _FakeScale()},
        backend=backend,
        terminal=_FakeWatcherTerminal(),
        user_locks={},
        clock=lambda: float(now_ts),
        trace_recorder=recorder,
    )

    status = await watcher.run_user_cycle("me")
    assert status == "workout_reviewed"
    assert not stale_trace.exists()

    pending = store.get_latest_pending_proposal("me")
    assert pending is not None

    records = _read_jsonl(profile.traces_dir / "2026-12-28.jsonl")
    assert len(records) == 1
    rec = records[0]
    assert rec["event_type"] == "turn"
    assert rec["trigger"] == "workout"
    assert rec["mode"] == "proposal_only"
    assert rec["tier"] == "smart"
    assert rec["backend"] == "agy"
    assert rec["model"] == "gemini-4-carbon-high"
    assert rec["proposal_id"] == pending.id
    assert rec["proposal_parsed"] is True
    assert rec["tool_steps"][0]["tool"] == "zeppbridge/get_strength_progress"
    assert rec["tool_steps"][0]["ok"] is True
    assert rec["usage"] == {"input_tokens": 9000, "output_tokens": 300}
    assert rec["error"] is None


@pytest.mark.asyncio
async def test_watcher_distinguishes_malformed_proposal_vs_no_proposal(tmp_path: Path):
    tz = ZoneInfo("Asia/Shanghai")
    now_ts = int(datetime(2026, 12, 28, 8, 30, 0, tzinfo=tz).timestamp())
    profile = _make_user(tmp_path)
    store = StateStore(tmp_path / "state" / "bodypilot.db")
    store.init_db()
    store.save_watermark(WatcherWatermark(user_id="me", last_reviewed_workout_end_ts=1))
    recorder = TraceRecorder(tmp_path, enabled=True, clock=lambda: float(now_ts))

    # Case 1: Normal morning report with no proposal fence -> proposal_parsed is None
    watch = _FakeWatch()
    watch.today_sleep = SleepSnapshot(
        date="2026-12-28", duration_min=450, hrv=64.0, readiness=85.0, rhr=50.0
    )
    watcher_ok = SyncWatcher(
        root_dir=tmp_path,
        settings=GlobalSettings(_env_file=None),
        users={"me": profile},
        store=store,
        watches={"me": watch},
        scales={"me": _FakeScale()},
        backend=_ScriptedBackend(
            events=[BackendEvent(kind="done", text="晨间状态良好，按计划训练。")]
        ),
        terminal=_FakeWatcherTerminal(),
        user_locks={},
        clock=lambda: float(now_ts),
        trace_recorder=recorder,
    )
    assert await watcher_ok.run_user_cycle("me") == "morning_sent"

    # Case 2: Malformed ```proposal fence -> proposal_parsed is False
    watcher_bad = SyncWatcher(
        root_dir=tmp_path,
        settings=GlobalSettings(_env_file=None),
        users={"me": profile},
        store=store,
        watches={"me": watch},
        scales={"me": _FakeScale()},
        backend=_ScriptedBackend(
            events=[BackendEvent(kind="done", text="建议降阶。\n```proposal\n{bad json\n```")]
        ),
        terminal=_FakeWatcherTerminal(),
        user_locks={},
        clock=lambda: float(now_ts),
        trace_recorder=recorder,
    )
    await watcher_bad._run_proposal_turn(
        profile=profile,
        prompt="[AUTO_MORNING_REPORT] test",
        tier="fast",
        report_kind="morning",
        card_title="晨报",
        today_str="2026-12-28",
    )

    records = _read_jsonl(profile.traces_dir / "2026-12-28.jsonl")
    assert len(records) == 2
    assert records[0]["proposal_id"] is None
    assert records[0]["proposal_parsed"] is None
    assert records[1]["proposal_id"] is None
    assert records[1]["proposal_parsed"] is False


@pytest.mark.asyncio
async def test_watcher_records_turn_even_on_backend_error(tmp_path: Path):
    tz = ZoneInfo("Asia/Shanghai")
    now_ts = int(datetime(2026, 12, 28, 9, 0, 0, tzinfo=tz).timestamp())
    profile = _make_user(tmp_path)
    store = StateStore(tmp_path / "state" / "bodypilot.db")
    store.init_db()
    recorder = TraceRecorder(tmp_path, enabled=True, clock=lambda: float(now_ts))

    backend = _ScriptedBackend(
        events=[
            BackendEvent(kind="tool_call", tool_name="zeppbridge/get_baselines"),
            BackendEvent(kind="error", text="AI CLI timed out"),
        ]
    )
    watcher = SyncWatcher(
        root_dir=tmp_path,
        settings=GlobalSettings(_env_file=None),
        users={"me": profile},
        store=store,
        watches={"me": _FakeWatch()},
        scales={"me": _FakeScale()},
        backend=backend,
        terminal=_FakeWatcherTerminal(),
        user_locks={},
        clock=lambda: float(now_ts),
        trace_recorder=recorder,
    )
    with pytest.raises(RuntimeError, match="AI CLI timed out"):
        await watcher._run_proposal_turn(
            profile=profile,
            prompt="[AUTO_WORKOUT_REVIEW] err",
            tier="smart",
            report_kind="workout",
            card_title="复盘",
            today_str="2026-12-28",
        )

    records = _read_jsonl(profile.traces_dir / "2026-12-28.jsonl")
    assert len(records) == 1
    assert records[0]["error"] == "AI CLI timed out"
    assert records[0]["tool_steps"][0]["tool"] == "zeppbridge/get_baselines"


@pytest.mark.asyncio
async def test_actions_records_proposal_outcomes_for_approve_dismiss_partial_failed_and_chat(
    tmp_path: Path,
):
    tz = ZoneInfo("Asia/Shanghai")
    now_ts = int(datetime(2026, 12, 28, 20, 0, 0, tzinfo=tz).timestamp())
    profile = _make_user(tmp_path)
    store = StateStore(tmp_path / "state" / "bodypilot.db")
    store.init_db()
    watch = _FakeWatch()
    cal = _FakeCalendar()
    recorder = TraceRecorder(tmp_path, enabled=True, clock=lambda: float(now_ts))
    actions = ActionExecutor(
        store=store,
        users={"me": profile},
        watches={"me": watch},
        calendars={"me": cal},
        scales={"me": _FakeScale()},
        trace_recorder=recorder,
    )

    p1 = store.create_proposal(
        "me", "微调1", json.dumps({"publish_watch": True, "calendar_changes": []}), "c1"
    )
    res1 = await actions.approve_proposal(p1.id, actor_staff_id="staff_001")
    assert res1.ok is True

    p2 = store.create_proposal(
        "me", "微调2", json.dumps({"publish_watch": False, "calendar_changes": []}), "c2"
    )
    res2 = await actions.dismiss_proposal(p2.id, actor_staff_id="staff_001")
    assert res2.ok is True

    p3 = store.create_proposal("me", "坏载荷", "{not-json", "c3")
    res3 = await actions.approve_proposal(p3.id, actor_staff_id="staff_001")
    assert res3.status == "partial_failed"

    p4 = store.create_proposal(
        "me", "聊天确认", json.dumps({"publish_watch": True, "calendar_changes": []}), "c4"
    )
    track = actions.mark_latest_approved_from_chat("me")
    assert track == "c4"

    records = _read_jsonl(profile.traces_dir / "2026-12-28.jsonl")
    assert len(records) == 4
    assert [(r["proposal_id"], r["status"], r["source"]) for r in records] == [
        (p1.id, "approved", "card"),
        (p2.id, "dismissed", "card"),
        (p3.id, "partial_failed", "card"),
        (p4.id, "approved", "chat"),
    ]


@pytest.mark.asyncio
async def test_dingtalk_chat_records_turn_on_success_error_and_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    tz = ZoneInfo("Asia/Shanghai")
    now_ts = int(datetime(2026, 12, 28, 21, 30, 0, tzinfo=tz).timestamp())
    profile = _make_user(tmp_path)
    store = StateStore(tmp_path / "state" / "bodypilot.db")
    store.init_db()
    actions = ActionExecutor(
        store=store,
        users={"me": profile},
        watches={"me": _FakeWatch()},
        calendars={"me": _FakeCalendar()},
        scales={"me": _FakeScale()},
    )
    recorder = TraceRecorder(tmp_path, enabled=True, clock=lambda: float(now_ts))
    api = _FakeDingTalkAPI()

    # 1) Normal chat with image attachment & tool call
    term_ok = DingTalkStreamTerminal(
        root_dir=tmp_path,
        settings=GlobalSettings(_env_file=None, cli_backend="agy"),
        users={"me": profile},
        store=store,
        backend=_ScriptedBackend(
            events=[
                BackendEvent(kind="session_id", session_id="sess_chat_1"),
                BackendEvent(kind="tool_call", tool_name="caldav-mcp/list_events"),
                BackendEvent(kind="tool_result", tool_name="caldav-mcp/list_events", tool_ok=True),
                BackendEvent(kind="done", text="已登记体重 74.0kg。"),
            ]
        ),
        actions=actions,
        api_client=api,
        trace_recorder=recorder,
    )
    await term_ok.handle_chat_message(
        staff_id="staff_001", text="帮我登记这张体脂秤截图", image_download_codes=["img_code_1"]
    )
    assert api.final_updates[-1] == "已登记体重 74.0kg。"

    # 2) Unexpected exception during stream still records turn with error and notifies user
    term_err = DingTalkStreamTerminal(
        root_dir=tmp_path,
        settings=GlobalSettings(_env_file=None, cli_backend="agy"),
        users={"me": profile},
        store=store,
        backend=_ScriptedBackend(raise_exc=RuntimeError("cli crashed")),
        actions=actions,
        api_client=api,
        trace_recorder=recorder,
    )
    await term_err.handle_chat_message(staff_id="staff_001", text="明天改练背")
    assert "cli crashed" in api.final_updates[-1]

    records = _read_jsonl(profile.traces_dir / "2026-12-28.jsonl")
    assert len(records) == 2
    assert records[0]["trigger"] == "chat"
    assert records[0]["mode"] == "interactive"
    assert records[0]["session_id"] == "sess_chat_1"
    assert len(records[0]["attachments"]) == 1
    assert records[0]["attachments"][0].endswith(".jpg")
    assert records[0]["response"] == "已登记体重 74.0kg。"
    assert records[1]["trigger"] == "chat"
    assert records[1]["error"] == "cli crashed"

    # 3) Trace write OSError must never break DingTalk reply delivery
    def _fail_open(self: Path, *args, **kwargs):
        if self.suffix == ".jsonl":
            raise PermissionError("disk full")
        return original_open(self, *args, **kwargs)

    original_open = Path.open
    monkeypatch.setattr(Path, "open", _fail_open)
    await term_ok.handle_chat_message(staff_id="staff_001", text="只看回复不受日志影响")
    assert api.final_updates[-1] == "已登记体重 74.0kg。"


def test_coach_runtime_wires_trace_recorder_from_env(tmp_path: Path):
    from app.main import CoachRuntime

    (tmp_path / ".env").write_text(
        "TRACE_ENABLED=true\nTRACE_RETENTION_DAYS=14\n", encoding="utf-8"
    )
    user_dir = tmp_path / "users" / "me"
    (user_dir / "memory").mkdir(parents=True)
    (user_dir / "profile.yaml").write_text(
        "user_id: me\nterminal:\n  kind: dingtalk\n  staff_id: staff_001\n",
        encoding="utf-8",
    )

    runtime = CoachRuntime.from_root(tmp_path)
    rec = runtime.watcher.trace_recorder
    assert rec is not None
    assert rec.enabled is True
    assert rec.retention_days == 14
    assert rec.root_dir == tmp_path
    assert runtime.terminal.trace_recorder is rec
    assert runtime.terminal.actions.trace_recorder is rec


@pytest.mark.asyncio
async def test_dingtalk_chat_records_turn_even_when_reply_delivery_fails(tmp_path: Path):
    tz = ZoneInfo("Asia/Shanghai")
    now_ts = int(datetime(2026, 12, 28, 22, 0, 0, tzinfo=tz).timestamp())
    profile = _make_user(tmp_path)
    store = StateStore(tmp_path / "state" / "bodypilot.db")
    store.init_db()
    actions = ActionExecutor(
        store=store,
        users={"me": profile},
        watches={"me": _FakeWatch()},
        calendars={"me": _FakeCalendar()},
        scales={"me": _FakeScale()},
    )
    recorder = TraceRecorder(tmp_path, enabled=True, clock=lambda: float(now_ts))

    class _FailingDeliveryAPI(_FakeDingTalkAPI):
        async def stream_card_update(
            self,
            out_track_id: str,
            content: str,
            is_finalize: bool = False,
            is_error: bool = False,
        ) -> None:
            raise RuntimeError("card api 502")

        async def send_oto_markdown(self, staff_id: str, title: str, markdown: str) -> None:
            raise RuntimeError("oto api 502")

    term = DingTalkStreamTerminal(
        root_dir=tmp_path,
        settings=GlobalSettings(_env_file=None, cli_backend="agy"),
        users={"me": profile},
        store=store,
        backend=_ScriptedBackend(
            events=[
                BackendEvent(kind="tool_call", tool_name="zeppbridge/get_baselines"),
                BackendEvent(
                    kind="tool_result", tool_name="zeppbridge/get_baselines", tool_ok=True
                ),
                BackendEvent(kind="done", text="已生成建议。"),
            ]
        ),
        actions=actions,
        api_client=_FailingDeliveryAPI(),
        trace_recorder=recorder,
    )

    with pytest.raises(RuntimeError, match="oto api 502"):
        await term.handle_chat_message(staff_id="staff_001", text="看看恢复情况")

    records = _read_jsonl(profile.traces_dir / "2026-12-28.jsonl")
    assert len(records) == 1
    assert records[0]["trigger"] == "chat"
    assert records[0]["response"] == "已生成建议。"
    assert records[0]["tool_steps"][0]["tool"] == "zeppbridge/get_baselines"
    assert "502" in (records[0]["error"] or "")


@pytest.mark.asyncio
async def test_watcher_cycle_survives_trace_cleanup_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    tz = ZoneInfo("Asia/Shanghai")
    now_ts = int(datetime(2026, 12, 28, 12, 0, 0, tzinfo=tz).timestamp())
    profile = _make_user(tmp_path)
    store = StateStore(tmp_path / "state" / "bodypilot.db")
    store.init_db()
    store.save_watermark(
        WatcherWatermark(
            user_id="me",
            last_reviewed_workout_end_ts=now_ts - 10,
            last_morning_report_date="2026-12-28",
        )
    )
    recorder = TraceRecorder(tmp_path, enabled=True, clock=lambda: float(now_ts))

    def _boom(*args, **kwargs):
        raise PermissionError("traces dir unreadable")

    monkeypatch.setattr(recorder, "cleanup_expired_traces", _boom)
    watcher = SyncWatcher(
        root_dir=tmp_path,
        settings=GlobalSettings(_env_file=None),
        users={"me": profile},
        store=store,
        watches={"me": _FakeWatch()},
        scales={"me": _FakeScale()},
        backend=_ScriptedBackend(),
        terminal=_FakeWatcherTerminal(),
        user_locks={},
        clock=lambda: float(now_ts),
        trace_recorder=recorder,
    )
    assert await watcher.run_user_cycle("me") == "idle"
