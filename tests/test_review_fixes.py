from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.actions import ActionExecutor
from app.backends import (
    PROPOSAL_ONLY_DENY_SETTINGS,
    SubprocessCLIBackend,
    build_backend,
)
from app.config import GlobalSettings, TerminalConfig, UserProfile
from app.providers.terminal.calendar import (
    CalDAVCalendarClient,
    CalendarEventSpec,
)
from app.providers.terminal.dingtalk import DingTalkStreamTerminal
from app.providers.watch.base import SleepSnapshot, SyncResult, SyncStatus, WorkoutRecord
from app.providers.watch.zepp import ZeppWatchProvider
from app.state import StateStore
from app.watcher import SyncWatcher

ROOT = Path(__file__).resolve().parents[1]


# --- Critical #1 & #2 & Important #2: agy 1.6.4 stream-json + command(*) deny + stderr/64KiB ---


@pytest.mark.asyncio
async def test_agy_164_real_stream_json_format_and_denied_actions(tmp_path: Path):
    fake_agy = tmp_path / "fake_agy_164.py"
    fake_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        'big_chunk = "x" * 70_000\n'
        'sys.stderr.write("stderr noise\\n" * 500)\n'
        "sys.stderr.flush()\n"
        'print(json.dumps({"event":"init","conversation_id":"conv-real-1",'
        '"init":{"model":"gemini-4-carbon-high","tools":["call_mcp_tool"]}}))\n'
        'print(json.dumps({"event":"step_update","step_update":{"state":"DONE",'
        '"step_type":"tool","tool_name":"call_mcp_tool","tool_info":{"name":"call_mcp_tool",'
        '"parameters":{"server":"zeppbridge","tool":"publish_training_plan"},'
        '"output":big_chunk}}}))\n'
        'print(json.dumps({"event":"step_update","step_update":{"state":"ACTIVE",'
        '"step_type":"agent_response","text_delta":"已同步"}}))\n'
        'print(json.dumps({"event":"result","result":{"conversation_id":"conv-real-1",'
        '"status":"SUCCESS","response":"已同步到手表与日历。","denied_actions":[]}}))\n',
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    backend = build_backend(GlobalSettings(cli_backend="agy", agy_bin=str(fake_agy)))
    events = [
        e async for e in backend.stream_turn("确认同步", tmp_path, None, "smart", "interactive")
    ]
    assert any(e.kind == "session_id" and e.session_id == "conv-real-1" for e in events)
    assert any(
        e.kind == "tool_result" and "publish_training_plan" in (e.tool_name or "") for e in events
    )
    assert any(e.kind == "text_delta" and e.text == "已同步" for e in events)
    assert any(e.kind == "done" and "已同步到手表与日历。" in e.text for e in events)


@pytest.mark.asyncio
async def test_agy_denied_actions_and_missing_binary_emit_error(tmp_path: Path):
    fake_agy = tmp_path / "fake_agy_denied.py"
    fake_agy.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        'print(json.dumps({"event":"result","result":{"status":"SUCCESS","response":"",'
        '"denied_actions":[{"tool":"write_file","reason":"untrusted"}]}}))\n',
        encoding="utf-8",
    )
    fake_agy.chmod(0o755)
    b1 = build_backend(GlobalSettings(cli_backend="agy", agy_bin=str(fake_agy)))
    evs1 = [e async for e in b1.stream_turn("hi", tmp_path, None, "fast", "interactive")]
    assert any(e.kind == "error" and "denied" in e.text.lower() for e in evs1)

    b2 = build_backend(GlobalSettings(cli_backend="agy", agy_bin="/nonexistent/agy_bin"))
    evs2 = [e async for e in b2.stream_turn("hi", tmp_path, None, "fast", "interactive")]
    assert any(e.kind == "error" for e in evs2)


def test_agy_settings_and_proposal_deny_block_command_star():
    deny_obj = json.loads(PROPOSAL_ONLY_DENY_SETTINGS)
    assert "command(*)" in deny_obj["permissions"]["deny"]

    agy_cfg = json.loads((ROOT / "deploy" / "agy_settings.example.json").read_text("utf-8"))
    assert "command(*)" in agy_cfg["permissions"]["deny"]
    assert "run_command(*)" not in agy_cfg["permissions"]["deny"]


def test_custom_backend_safe_quotes_and_claude_parser():
    b = build_backend(
        GlobalSettings(cli_backend="custom", custom_cli_cmd_template="my-cli -p {prompt}")
    )
    cmd = b.build_command('unmatched "quote and --flag', None, "fast", "interactive")
    assert cmd == ["my-cli", "-p", 'unmatched "quote and --flag']

    claude_line = json.dumps(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "周四改轻松跑"},
                    {"type": "tool_use", "name": "mcp__zeppbridge__publish_training_plan"},
                ]
            },
        }
    )
    evs = SubprocessCLIBackend._parse_stream_line(claude_line)
    assert any(e.kind == "text_delta" and "周四改轻松跑" in e.text for e in evs)
    assert any(
        e.kind == "tool_call" and "publish_training_plan" in (e.tool_name or "") for e in evs
    )


# --- Critical #3 & Important #5: CalDAV RFC 5545 UTC DTSTART, save-before-delete, naive sort ---


class _TrackingEvent:
    def __init__(self, data: str, store: list[_TrackingEvent]) -> None:
        self.data = data
        self._store = store

    def delete(self) -> None:
        if self in self._store:
            self._store.remove(self)


class _TrackingCalendar:
    def __init__(self, name: str, initial: list[str] | None = None) -> None:
        self._name = name
        self.stored: list[_TrackingEvent] = []
        self.fail_save = False
        self.events_calls = 0
        for raw in initial or []:
            self.stored.append(_TrackingEvent(raw, self.stored))

    def get_display_name(self) -> str:
        return self._name

    def events(self) -> list[_TrackingEvent]:
        self.events_calls += 1
        return list(self.stored)

    def search(self, start=None, end=None, event=True, expand=True) -> list[_TrackingEvent]:
        return list(self.stored)

    def save_event(self, ical: str) -> _TrackingEvent:
        if self.fail_save:
            raise RuntimeError("CalDAV 503 on save")
        ev = _TrackingEvent(ical, self.stored)
        self.stored.append(ev)
        return ev


class _TrackingDAVClient:
    def __init__(self, cals: list[_TrackingCalendar]) -> None:
        self._cals = cals
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def principal(self):
        cals = self._cals

        class _P:
            def calendars(self_inner):
                return cals

        return _P()


def test_caldav_fixed_offset_emits_utc_no_invalid_tzid_and_preserves_old_on_save_fail():
    old_ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        "SUMMARY:旧课表\r\nDESCRIPTION:[ZC-PLAN:2026-12-31-1]\\n旧内容\r\n"
        "DTSTART:20261231T110000Z\r\nDTEND:20261231T120000Z\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    cal = _TrackingCalendar("训练计划", [old_ics])
    dav_holder: list[_TrackingDAVClient] = []

    def factory(*a, **kw):
        c = _TrackingDAVClient([cal])
        dav_holder.append(c)
        return c

    client = CalDAVCalendarClient("https://example.com", "u", "p", "训练计划", factory)
    cst = timezone(timedelta(hours=8))
    spec = CalendarEventSpec(
        marker="[ZC-PLAN:2026-12-31-1]",
        summary="🏃有氧: Z2 轻松跑",
        description="热身 5m",
        start=datetime(2026, 12, 31, 19, 0, tzinfo=cst),
        end=datetime(2026, 12, 31, 19, 35, tzinfo=cst),
    )

    # Save failure must NOT delete existing event
    cal.fail_save = True
    with pytest.raises(RuntimeError):
        client.upsert_event(spec)
    assert len(cal.stored) == 1
    assert dav_holder[-1].closed is True

    # Successful save serializes valid UTC Z timestamps (no TZID="UTC+08:00")
    cal.fail_save = False
    client.upsert_event(spec)
    assert len(cal.stored) == 1
    saved = cal.stored[0].data
    assert "UTC+08:00" not in saved
    assert "DTSTART:20261231T110000Z" in saved


def test_caldav_naive_dtstart_sorting_and_missing_calendar_raises():
    naive_ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        "SUMMARY:浮动时间\r\nDESCRIPTION:[ZC-PLAN:2026-12-31-1]\r\n"
        "DTSTART:20261231T190000\r\nDTEND:20261231T200000\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    allday_ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        "SUMMARY:全天\r\nDESCRIPTION:[ZC-PLAN:2026-12-31-2]\r\n"
        "DTSTART;VALUE=DATE:20261231\r\nDTEND;VALUE=DATE:20270101\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    cal = _TrackingCalendar("训练计划", [naive_ics, allday_ics])
    client = CalDAVCalendarClient(
        "https://example.com",
        "u",
        "p",
        "训练计划",
        dav_client_factory=lambda *a, **kw: _TrackingDAVClient([cal]),
        tz_name="Asia/Shanghai",
    )
    upcoming = client.list_upcoming(days=7)
    assert len(upcoming) == 2
    assert all(ev.start.tzinfo is not None for ev in upcoming)

    # Missing target calendar must raise rather than silently falling back to another calendar
    other_cal = _TrackingCalendar("公司主日历", [])
    bad_client = CalDAVCalendarClient(
        "https://example.com",
        "u",
        "p",
        "训练计划",
        dav_client_factory=lambda *a, **kw: _TrackingDAVClient([other_cal]),
    )
    with pytest.raises(RuntimeError, match="训练计划"):
        bad_client.list_upcoming(days=7)


# --- Critical #4 & Important #8: systemd PATH + VNC/install hardening ---


def test_systemd_service_sets_local_bin_path_and_install_hardening():
    unit = (ROOT / "deploy" / "bodypilot.service").read_text("utf-8")
    assert "%h/.local/bin" in unit and "PATH=" in unit

    script = (ROOT / "deploy" / "install_ubuntu.sh").read_text("utf-8")
    assert "80-nvidia-pm.rules" in script
    assert "logind.conf.d" in script


# --- Critical #5 & #6 & Important #1: DingTalk audio/richText, async ACK, msgId dedup, PNG ext ---


class _MockDTAPI:
    def __init__(self) -> None:
        self.sent_texts: list[str] = []
        self.delivered_cards: list[dict] = []
        self.stream_updates: list[dict] = []
        self.updated_cards: list[dict] = []
        self.downloaded_paths: list[Path] = []
        self.download_bytes: bytes = b"\x89PNG\r\n\x1a\nfake-png"

    async def send_oto_markdown(self, staff_id: str, title: str, markdown: str) -> None:
        self.sent_texts.append(markdown)

    async def create_and_deliver_card(
        self, staff_id, title, markdown, proposal_id=None, streaming=False
    ) -> str:
        tid = f"t_{len(self.delivered_cards) + 1}"
        self.delivered_cards.append({"staff_id": staff_id, "title": title, "markdown": markdown})
        return tid

    async def stream_card_update(
        self, out_track_id, content, is_finalize=False, is_error=False
    ) -> None:
        self.stream_updates.append(
            {"track": out_track_id, "content": content, "finalize": is_finalize, "error": is_error}
        )

    async def update_card_status(self, out_track_id, status_banner) -> None:
        self.updated_cards.append({"track": out_track_id, "status": status_banner})

    async def download_robot_media(
        self, download_code: str, dest: Path, max_bytes: int = 10_485_760
    ) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        # Inspect magic bytes to choose extension just like real client
        suffix = ".png" if self.download_bytes.startswith(b"\x89PNG") else dest.suffix
        final = dest.with_suffix(suffix)
        final.write_bytes(self.download_bytes)
        self.downloaded_paths.append(final)
        return final


class _SlowFakeBackend:
    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.attachments: list[list[Path]] = []
        self.delay = 0.05

    async def stream_turn(self, prompt, cwd, session_id, tier, mode, attachments=None):
        await asyncio.sleep(self.delay)
        self.prompts.append(prompt)
        self.attachments.append(list(attachments or []))
        from app.backends import BackendEvent

        yield BackendEvent(kind="done", text="已收到")


@pytest.mark.asyncio
async def test_dingtalk_audio_richtext_nonblocking_ack_and_msgid_dedup(tmp_path: Path):
    store = StateStore(tmp_path / "ui.db")
    store.init_db()
    u_dir = tmp_path / "users" / "me"
    (u_dir / "memory").mkdir(parents=True)
    (u_dir / "memory" / "athlete_profile.md").write_text("---\ninitialized: true\n---\n", "utf-8")
    profile = UserProfile(
        user_id="me", root_dir=u_dir, terminal=TerminalConfig(staff_id="staff_001")
    )
    api = _MockDTAPI()
    backend = _SlowFakeBackend()

    class _DummyActions:
        async def approve_proposal(self, pid, actor_staff_id): ...
        async def dismiss_proposal(self, pid, actor_staff_id): ...
        def mark_latest_approved_from_chat(self, uid):
            return None

        def render_schedule_markdown(self, uid):
            return ""

        def render_profile_markdown(self, uid):
            return ""

    term = DingTalkStreamTerminal(
        tmp_path, GlobalSettings(), {"me": profile}, store, backend, _DummyActions(), api
    )

    # 1) Audio message uses content.recognition as text, NEVER downloads AMR as image
    audio_payload = {
        "msgId": "msg-audio-1",
        "msgtype": "audio",
        "senderStaffId": "staff_001",
        "content": {"recognition": "今晚加班推迟到明天", "downloadCode": "amr_code_123"},
    }
    text, codes = term.extract_incoming_content(audio_payload)
    assert text == "今晚加班推迟到明天"
    assert codes == []

    # 2) RichText message extracts caption + multiple image download codes
    rt_payload = {
        "msgId": "msg-rt-1",
        "msgtype": "richText",
        "senderStaffId": "staff_001",
        "content": {
            "richText": [
                {"text": "这是今早体脂秤截图"},
                {"pictureDownloadCode": "img_code_1", "downloadCode": "img_code_1"},
                {"downloadCode": "img_code_2"},
            ]
        },
    }
    rt_text, rt_codes = term.extract_incoming_content(rt_payload)
    assert "体脂秤截图" in rt_text
    assert rt_codes == ["img_code_1", "img_code_2"]

    # 3) Non-blocking ACK + msgId dedup: dispatching same msgId twice runs backend only ONCE
    backend.delay = 0.08
    t0 = asyncio.get_running_loop().time()
    term.enqueue_chat_event(audio_payload)
    term.enqueue_chat_event(audio_payload)  # duplicate redelivery
    elapsed = asyncio.get_running_loop().time() - t0
    assert elapsed < 0.05  # immediate ACK
    await term.drain_background_tasks()
    assert len(backend.prompts) == 1
    assert "今晚加班推迟到明天" in backend.prompts[0]


# --- Critical #7 & Important #6: Watcher cold-start, batching, details, proposal strip ---


@pytest.mark.asyncio
async def test_watcher_cold_start_does_not_flood_history_or_night_morning(tmp_path: Path):
    store = StateStore(tmp_path / "ui.db")
    store.init_db()
    u_dir = tmp_path / "users" / "me"
    (u_dir / "memory").mkdir(parents=True)
    (u_dir / "reports").mkdir(parents=True)
    profile = UserProfile(
        user_id="me",
        timezone="Asia/Shanghai",
        root_dir=u_dir,
        terminal=TerminalConfig(staff_id="staff_001"),
    )
    tz = ZoneInfo("Asia/Shanghai")
    night_ts = int(datetime(2026, 12, 28, 22, 0, tzinfo=tz).timestamp())
    old_workout = WorkoutRecord(
        "w_old", "running", night_ts - 86400 * 30, night_ts - 86400 * 30 + 1800, 30
    )

    class _W:
        def __init__(self):
            self.next_sync = SyncResult(SyncStatus.OK)
            self.workouts = [old_workout]
            self.sleep = SleepSnapshot("2026-12-28", 450, 60.0, 80.0, 52.0)

        async def sync_incremental(self):
            return self.next_sync

        def get_today_sleep(self, d):
            return self.sleep

        def get_workouts_after(self, ts):
            return [w for w in self.workouts if w.end_ts > ts]

        def get_active_plan(self, days=7, from_date=None):
            return []

        async def publish_training_plan(self):
            return {"ok": True}

    class _B:
        calls = 0

        async def stream_turn(self, *a, **kw):
            self.calls += 1
            from app.backends import BackendEvent

            yield BackendEvent(
                kind="done",
                text='复盘\n```proposal\n{"summary":"s","publish_watch":false,"calendar_changes":[]}\n```',
            )

    class _T:
        cards: list[dict] = []
        alerts: list[dict] = []
        fail_alert = False

        async def send_proactive_card(self, user_id, title, markdown, proposal_id=None):
            self.cards.append({"md": markdown, "proposal_id": proposal_id})
            return "c1"

        async def send_alert(self, user_id, title, markdown):
            if self.fail_alert:
                raise RuntimeError("DingTalk down")
            self.alerts.append({"title": title})

        async def update_card_status(self, tid, status):
            pass

    w, b, t = _W(), _B(), _T()
    watcher = SyncWatcher(
        tmp_path,
        GlobalSettings(),
        {"me": profile},
        store,
        {"me": w},
        {},
        b,
        t,
        {"me": asyncio.Lock()},
        clock=lambda: float(night_ts),
    )
    status = await watcher.run_user_cycle("me")
    assert status == "cold_start_seeded"
    assert b.calls == 0
    wm = store.get_watermark("me")
    assert wm.last_reviewed_workout_end_ts >= night_ts
    assert wm.last_morning_report_date == "2026-12-28"

    # Also verify details_remaining defers workout review
    w.workouts.append(WorkoutRecord("w_new", "strength", night_ts + 100, night_ts + 2500, 40))
    w.next_sync = SyncResult(SyncStatus.OK, details_remaining=True)
    watcher.clock = lambda: float(night_ts + 5000)
    assert (await watcher.run_user_cycle("me")) == "details_pending"
    assert b.calls == 0

    # Once details drained, card markdown must strip raw ```proposal JSON fence
    w.next_sync = SyncResult(SyncStatus.OK, details_remaining=False)
    assert (await watcher.run_user_cycle("me")) == "workout_reviewed"
    assert "```proposal" not in t.cards[-1]["md"]


# --- Important #3: ActionExecutor pre-validates calendar_changes & unknown op / null alarm ---


@pytest.mark.asyncio
async def test_action_executor_rejects_unknown_op_before_watch_publish(tmp_path: Path):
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
        def apply_changes(self, changes):
            return {"upserted": 0, "deleted": 0}

    watch = _Watch()
    ex = ActionExecutor(store, {"me": profile}, {"me": watch}, {"me": _Cal()}, {})
    bad_payload = json.dumps(
        {
            "summary": "bad op",
            "publish_watch": True,
            "calendar_changes": [{"op": "create", "marker": "[ZC-PLAN:2026-12-30-1]"}],
        }
    )
    prop = store.create_proposal("me", "bad op", bad_payload, "card_bad")
    res = await ex.approve_proposal(prop.id, actor_staff_id="staff_001")
    assert res.ok is False
    assert watch.publish_calls == 0  # MUST NOT publish to watch before validating calendar_changes!

    # null alarm_minutes_before must coerce cleanly to default 30 instead of TypeError
    null_alarm_payload = json.dumps(
        {
            "summary": "null alarm ok",
            "publish_watch": False,
            "calendar_changes": [
                {
                    "op": "upsert",
                    "marker": "[ZC-PLAN:2026-12-30-1]",
                    "summary": "🏃有氧",
                    "start": "2026-12-30T19:00:00+08:00",
                    "end": "2026-12-30T19:30:00+08:00",
                    "alarm_minutes_before": None,
                }
            ],
        }
    )
    p2 = store.create_proposal("me", "null alarm", null_alarm_payload, "card_null_alarm")
    res2 = await ex.approve_proposal(p2.id, actor_staff_id="staff_001")
    assert res2.ok is True


@pytest.mark.asyncio
async def test_alert_cooldown_not_burned_when_send_fails_and_store_closes_connections(
    tmp_path: Path,
):
    store = StateStore(tmp_path / "ui.db")
    store.init_db()
    u_dir = tmp_path / "users" / "me"
    (u_dir / "memory").mkdir(parents=True)
    profile = UserProfile(
        user_id="me",
        timezone="Asia/Shanghai",
        root_dir=u_dir,
        terminal=TerminalConfig(staff_id="staff_001"),
    )

    class _AuthFailWatch:
        async def sync_incremental(self):
            return SyncResult(SyncStatus.AUTH_EXPIRED, "exit 3")

        def get_today_sleep(self, d):
            return None

        def get_workouts_after(self, ts):
            return []

        def get_active_plan(self, days=7, from_date=None):
            return []

        async def publish_training_plan(self):
            return {"ok": True}

    class _FlakyTerminal:
        def __init__(self):
            self.fail = True
            self.sent = 0

        async def send_proactive_card(self, user_id, title, markdown, proposal_id=None):
            return None

        async def send_alert(self, user_id, title, markdown):
            if self.fail:
                raise RuntimeError("temporary network failure")
            self.sent += 1

        async def update_card_status(self, tid, status):
            pass

    term = _FlakyTerminal()
    watcher = SyncWatcher(
        tmp_path,
        GlobalSettings(),
        {"me": profile},
        store,
        {"me": _AuthFailWatch()},
        {},
        _SlowFakeBackend(),
        term,
        {"me": asyncio.Lock()},
        clock=lambda: 1798400000.0,
    )
    with pytest.raises(RuntimeError):
        await watcher.run_user_cycle("me")
    # Alert failed to send -> cooldown must NOT be burned
    term.fail = False
    assert (await watcher.run_user_cycle("me")) == "auth_expired"
    assert term.sent == 1
    # Now cooldown IS active
    assert (await watcher.run_user_cycle("me")) == "auth_expired"
    assert term.sent == 1

    # Verify StateStore closes every SQLite connection after _tx exits
    with store._tx() as conn:
        conn.execute("SELECT 1")
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


# --- Important #7: ZeppWatchProvider bool("0") nap bug & nap-only day returns None ---


def test_zepp_nap_text_zero_is_main_sleep_and_nap_only_returns_none(tmp_path: Path):
    db = tmp_path / "zepp.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE sleep_session (
            date TEXT, duration_min INTEGER, is_nap TEXT, sleep_hrv REAL
        );
        INSERT INTO sleep_session VALUES ('2026-12-28', 460, '0', 61.0);
        INSERT INTO sleep_session VALUES ('2026-12-29', 30, '1', NULL);
        """
    )
    conn.commit()
    conn.close()
    provider = ZeppWatchProvider(tmp_path)
    s1 = provider.get_today_sleep("2026-12-28")
    assert s1 is not None and s1.duration_min == 460
    assert provider.get_today_sleep("2026-12-29") is None
