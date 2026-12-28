# BodyPilot Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a self-hosted Linux AI health assistant and training coach for Amazfit T-Rex 3 + Xiaomi phone (via a free empty-team DingTalk Stream bot) with dual-calendar sync, three-tier pluggable device providers (`terminal`/`watch`/`scale`), hot-swappable local AI CLI backend (defaulting to `agy` CLI), and ASUS FX502VM Ubuntu 24.04 deployment tooling.

**Architecture:** Two cleanly decoupled layers in `./bodypilot` (portable to Ubuntu `/srv/bodypilot`). End 1 hosts portable local `stdio` MCP configs (`ZeppBridge v3.4.1+`, `langmail/caldav-mcp`), `bodypilot-coach/SKILL.md` + `AGENTS.md`, and per-user file memory (`users/<user_id>/`); End 2 is a single-process Python asyncio service combining `dingtalk-stream`, `APScheduler` debounced sync watching, deterministic proposal publishing (`actions.py`), and a pluggable `CLIBackend` adapter with hard runtime tool-deny isolation for background runs.

**Tech Stack:** Python 3.12+ (`uv`, `pydantic-settings`, `PyYAML`, `caldav`, `icalendar`, `mcp`, `dingtalk-stream`, `APScheduler`, `httpx`, `pytest`, `pytest-asyncio`, `ruff`), Node.js >=22.20 (`langmail/caldav-mcp`), `ZeppBridge v3.4.1+`, `agy` CLI (`v1.6.4+`), Ubuntu 24.04 `systemd --user`.

**Spec:** [2026-12-28-bodypilot-design.md](../specs/2026-12-28-bodypilot-design.md)

## Global Constraints

- Target project directory on macOS for dev/verification: `./bodypilot`; production Linux path: `/srv/bodypilot`.
- Python >= 3.12 via `uv`; Node.js >= 22.20 for `langmail/caldav-mcp`.
- `ZeppBridge >= v3.4.1`; `ZEPPBRIDGE_CREDENTIAL_STORE=file`; `zepp-data/` mode `0700`, `credentials.json` mode `0600`.
- MCP server aliases MUST NOT contain underscores `_` (`zeppbridge`, `caldav-mcp`).
- `zeppbridge-cli` exit codes: `0` = OK, `8` = detail queue has remaining/backoff items (NOT an error), `4` = write lock busy (skip cycle), `3` = auth/`apptoken` expired (throttled alert max once per 12h).
- Watch workout name `<= 14` chars; empty 7-day watch-pushable window placeholder = `RUNNING` `"15m 恢复跑[可跳过]"` (12 chars; NEVER `WALKING`).
- CalDAV event marker `[ZC-PLAN:YYYY-MM-DD-N]` on line 1 of `DESCRIPTION`; `SUMMARY <= 28` Chinese chars; `VALARM` `-PT30M` (`alarms` in `caldav-mcp`).
- Default `agy` model slugs: `fast` = `gemini-4-hydrogen-medium`, `smart` = `gemini-4-carbon-high`.
- Background `mode="proposal_only"` runs in an isolated session (never sharing interactive `chat_session_id`) with runtime deny on `agy`: `--settings '{"permissions":{"deny":["mcp(zeppbridge/publish_training_plan)","mcp(caldav-mcp/create_event)","mcp(caldav-mcp/update_event)","mcp(caldav-mcp/delete_event)"]}}'`.
- Interactive CLI session rotates after 25 turns or Monday 00:00 local time.
- Sync schedule: every 10 minutes; post-workout quiet debounce = 20 minutes after `max(end_time)` merging contiguous sessions with gaps `< 45` minutes; morning report gates on `sleep` + (`readiness` or `hrv`) with 30-minute wait / `10:00` local fallback.
- `NO_PROXY="localhost,127.0.0.1,100.64.0.0/10,.ts.net,.dingtalk.com,.alicdn.com,.zepp.com,.huami.com,.qq.com,.jianguoyun.com,.163.com"`.
- Target hardware: ASUS FX502VM (`i7-7700HQ` + `GTX 1060` Pascal Optimus); NEVER install `-open` NVIDIA driver; `prime-select intel` + PCI Runtime PM; `HandleLidSwitch=ignore`; `consoleblank=60`; `wifi.powersave=2`; `asus-nb-wmi` 60% charge threshold check.
- Strict per-user isolation: all user artifacts under `users/<user_id>/`, all `bodypilot.db` rows keyed by `user_id`, DingTalk `senderStaffId` checked on every message and card action.

## Review Focus

1. **Duplicate/stale proposal approval or cross-user button spoof**: Rapid double-clicks on `[✅ 确认同步手表与日历]`, clicking a proposal superseded by a newer one, or a mismatched `senderStaffId` clicking another user's card must be rejected atomically without double-publishing to Zepp or CalDAV. *(Pinned in Task 5)*
2. **Malformed CLI output or broken `proposal` JSON block**: Non-JSON log noise on `agy` stdout/stderr or invalid JSON inside a Markdown `proposal` block must not crash the daemon or corrupt `pending_proposals`. *(Pinned in Task 3)*
3. **Midnight-crossing gym combo & daytime naps in `zepp.db`**: A 23:40–00:20 strength session followed by 00:25–00:50 treadmill cardio must merge into one session via Unix epoch timestamps, and short daytime naps must not trigger the morning health report. *(Pinned in Task 4 & Task 7)*
4. **CalDAV duplicate markers & partial failure on approve**: Pre-existing duplicate `[ZC-PLAN:YYYY-MM-DD-N]` events must be deduplicated cleanly; if CalDAV fails after `publish_training_plan`, `approve_proposal` must record `partial_failed` rather than falsely marking `approved`. *(Pinned in Task 2 & Task 5)*
5. **Unknown DingTalk sender, uninitialized profile, or failed image download**: An unregistered `senderStaffId` gets a polite rejection without calling the CLI; a user with `initialized: false` gets Onboarding context injected automatically; a missing/oversized image download fails gracefully without stalling the Stream client. *(Pinned in Task 6)*

## File Structure

```text
./bodypilot/
├── pyproject.toml
├── .env.example
├── README.md
├── AGENTS.md
├── GEMINI.md -> AGENTS.md
├── CLAUDE.md -> AGENTS.md
├── .agents/skills/bodypilot-coach/SKILL.md
├── docs/superpowers/
│   ├── specs/2026-12-28-bodypilot-design.md
│   └── plans/2026-12-28-bodypilot-plan.md
├── users/me/
│   ├── profile.yaml.example
│   ├── memory/athlete_profile.md
│   ├── memory/body_metrics.csv
│   └── memory/strength_progression.md
├── app/
│   ├── __init__.py
│   ├── config.py
│   ├── state.py
│   ├── backends.py
│   ├── actions.py
│   ├── watcher.py
│   ├── main.py
│   └── providers/
│       ├── __init__.py
│       ├── terminal/{__init__.py,base.py,dingtalk.py,calendar.py}
│       ├── watch/{__init__.py,base.py,zepp.py}
│       └── scale/{__init__.py,base.py,zepp_and_manual.py}
├── deploy/
│   ├── install_ubuntu.sh
│   ├── bodypilot.service
│   ├── bodypilot-vnc.service
│   ├── mcp_config.example.json
│   └── agy_settings.example.json
└── tests/
    ├── test_config_and_state.py
    ├── test_calendar_and_scale.py
    ├── test_backends.py
    ├── test_watch_zepp.py
    ├── test_actions.py
    ├── test_dingtalk_terminal.py
    ├── test_watcher_and_main.py
    └── test_skill_and_deploy.py
```

---

### Task 1: Project Scaffold, Config Loader & User-Scoped SQLite State Store

**Files:**
- Create: `pyproject.toml`, `.env.example`, `.gitignore`
- Create: `docs/superpowers/specs/2026-12-28-bodypilot-design.md`, `docs/superpowers/plans/2026-12-28-bodypilot-plan.md`
- Create: `users/me/profile.yaml.example`, `users/me/memory/athlete_profile.md`, `users/me/memory/body_metrics.csv`, `users/me/memory/strength_progression.md`
- Create: `app/__init__.py`, `app/config.py`, `app/state.py`
- Test: `tests/test_config_and_state.py`

**Interfaces:**
- Consumes: none (foundation task)
- Produces:
  - `app/config.py`: `GlobalSettings`, `TerminalConfig`, `WatchConfig`, `ScaleConfig`, `UserProfile`, `load_settings(env_file: Path | None = None) -> GlobalSettings`, `load_users(root: Path) -> dict[str, UserProfile]`
  - `app/state.py`: `ProposalRecord`, `SessionState`, `WatcherWatermark`, `StateStore(db_path: Path)` with methods:
    - `init_db() -> None`
    - `get_session(user_id: str) -> SessionState | None`
    - `upsert_session(user_id: str, session_id: str, turn_count: int, rotated_at: int) -> None`
    - `create_proposal(user_id: str, summary: str, payload_json: str, card_out_track_id: str | None = None) -> ProposalRecord` (atomically supersedes prior `pending` proposals for that `user_id`)
    - `get_proposal(proposal_id: str) -> ProposalRecord | None`
    - `get_latest_pending_proposal(user_id: str) -> ProposalRecord | None`
    - `claim_proposal_for_publish(proposal_id: str, user_id: str) -> ProposalRecord | None` (atomic `pending -> publishing` transition; returns `None` if already claimed/approved/superseded/wrong user)
    - `finish_proposal(proposal_id: str, status: Literal["approved", "dismissed", "partial_failed"], error: str | None = None) -> None`
    - `get_watermark(user_id: str) -> WatcherWatermark`
    - `save_watermark(wm: WatcherWatermark) -> None`
    - `should_send_alert(user_id: str, alert_key: str, now_ts: int, cooldown_sec: int = 43200) -> bool`

- [ ] **Step 1: Initialize git repo, `uv` project, default user templates, and copy spec/plan**

Create `./bodypilot`, run `git init`, create `pyproject.toml` (Python `>=3.12`, runtime deps `pydantic>=2.10`, `pydantic-settings>=2.7`, `PyYAML>=6.0`, `caldav>=1.4`, `icalendar>=6.1`, `mcp>=1.6`, `dingtalk-stream>=0.24`, `APScheduler>=3.10`, `httpx>=0.28`; dev deps `pytest>=8.3`, `pytest-asyncio>=0.25`, `ruff>=0.9`), `.gitignore`, `.env.example`, `users/me/profile.yaml.example`, initial `users/me/memory/athlete_profile.md` (YAML frontmatter with `initialized: false`), `users/me/memory/body_metrics.csv` (header: `date,source,weight_kg,body_fat_pct,muscle_kg,visceral_fat,bmr_kcal`), and `users/me/memory/strength_progression.md`. Copy spec & plan into `docs/superpowers/`.

- [ ] **Step 2: Write the failing test in `tests/test_config_and_state.py`**

```python
from pathlib import Path
import yaml
from app.config import load_settings, load_users
from app.state import StateStore

def test_load_users_and_isolation(tmp_path: Path):
    u1 = tmp_path / "users" / "me"
    u1.mkdir(parents=True)
    (u1 / "profile.yaml").write_text(yaml.safe_dump({
        "user_id": "me",
        "display_name": "Me",
        "timezone": "Asia/Shanghai",
        "terminal": {"kind": "dingtalk", "staff_id": "staff_001", "caldav_url": "https://calendar.dingtalk.com", "caldav_username": "u", "caldav_password": "p", "calendar_name": "训练计划"},
        "watch": {"kind": "zepp", "data_dir": "zepp-data"},
        "scale": {"kind": "zepp_and_manual"},
    }), encoding="utf-8")
    users = load_users(tmp_path)
    assert "me" in users
    assert users["me"].terminal.staff_id == "staff_001"
    assert users["me"].watch.resolved_data_dir(u1) == u1 / "zepp-data"

def test_proposal_atomic_claim_and_supersede(tmp_path: Path):
    store = StateStore(tmp_path / "bodypilot.db")
    store.init_db()
    p1 = store.create_proposal("me", "plan 1", '{"events": []}', "track_1")
    p2 = store.create_proposal("me", "plan 2", '{"events": []}', "track_2")
    assert store.get_proposal(p1.id).status == "superseded"
    assert store.claim_proposal_for_publish(p1.id, "me") is None
    assert store.claim_proposal_for_publish(p2.id, "other_user") is None
    claimed = store.claim_proposal_for_publish(p2.id, "me")
    assert claimed is not None and claimed.status == "publishing"
    assert store.claim_proposal_for_publish(p2.id, "me") is None
    store.finish_proposal(p2.id, "approved")
    assert store.get_proposal(p2.id).status == "approved"

def test_alert_throttle_12h(tmp_path: Path):
    store = StateStore(tmp_path / "bodypilot.db")
    store.init_db()
    assert store.should_send_alert("me", "zepp_auth_expired", now_ts=1000) is True
    assert store.should_send_alert("me", "zepp_auth_expired", now_ts=1000 + 3600) is False
    assert store.should_send_alert("me", "zepp_auth_expired", now_ts=1000 + 43201) is True
```

- [ ] **Step 3: Run test to verify it fails**

Run: `uv run pytest tests/test_config_and_state.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.config'`

- [ ] **Step 4: Implement `app/config.py` and `app/state.py`**

Implement Pydantic v2 models in `app/config.py` (`GlobalSettings` with defaults `cli_backend="agy"`, `agy_fast_model="gemini-4-hydrogen-medium"`, `agy_smart_model="gemini-4-carbon-high"`, `sync_interval_minutes=10`, `workout_debounce_minutes=20`, `workout_merge_gap_minutes=45`, `morning_wait_minutes=30`, `morning_fallback_hour=10`, `session_max_turns=25`) and `UserProfile` loader resolving per-user paths under `users/<user_id>/`. Implement `StateStore` in `app/state.py` using `sqlite3` with WAL mode, `BEGIN IMMEDIATE` atomic claim for `claim_proposal_for_publish`, and `user_id` column on all tables.

- [ ] **Step 5: Run test to verify it passes**

Run: `uv run pytest tests/test_config_and_state.py -v`
Expected: PASS (3 passed)

- [ ] **Step 6: Commit**

```bash
git add .
git commit -m "feat: scaffold bodypilot with user-isolated config and state store"
```

---

### Task 2: CalDAV Terminal Calendar & Scale Provider

**Files:**
- Create: `app/providers/__init__.py`, `app/providers/terminal/__init__.py`, `app/providers/terminal/calendar.py`
- Create: `app/providers/scale/__init__.py`, `app/providers/scale/base.py`, `app/providers/scale/zepp_and_manual.py`
- Test: `tests/test_calendar_and_scale.py`

**Interfaces:**
- Consumes: `TerminalConfig` from `app/config.py`
- Produces:
  - `app/providers/terminal/calendar.py`:
    - `CalendarEventSpec(marker: str, summary: str, description: str, start: datetime, end: datetime, alarm_minutes_before: int = 30)`
    - `CalendarChange(op: Literal["upsert", "delete"], marker: str, event: CalendarEventSpec | None = None)`
    - `CalDAVCalendarClient(url: str, username: str, password: str, calendar_name: str, dav_client_factory: Callable | None = None)` with `upsert_event(spec: CalendarEventSpec) -> str`, `delete_by_marker(marker: str) -> int`, `apply_changes(changes: list[CalendarChange]) -> dict[str, int]`, `list_upcoming(days: int = 7) -> list[CalendarEventSpec]`
    - `clamp_summary(summary: str, max_chars: int = 28) -> str`
  - `app/providers/scale/base.py`: `BodyMetricEntry`, `ScaleProvider` (Protocol with `sync_latest() -> list[BodyMetricEntry]`, `record_entry(entry: BodyMetricEntry) -> bool`, `get_recent_entries(limit: int = 10) -> list[BodyMetricEntry]`)
  - `app/providers/scale/zepp_and_manual.py`: `ZeppAndManualScaleProvider(csv_path: Path, zepp_db_path: Path | None = None)`

- [ ] **Step 1: Write the failing test in `tests/test_calendar_and_scale.py`**

```python
from datetime import datetime, timezone
from pathlib import Path
from app.providers.terminal.calendar import CalDAVCalendarClient, CalendarEventSpec, clamp_summary
from app.providers.scale.base import BodyMetricEntry
from app.providers.scale.zepp_and_manual import ZeppAndManualScaleProvider

def test_clamp_summary_and_valarm_and_dedup():
    assert len(clamp_summary("🏋️胸背力量训练超级长标题超出二十八个汉字需要截断测试文本")) <= 28
    # FakeCalDAVCalendar stores events in memory; pre-seed TWO duplicate events with same marker
    fake_cal = _make_fake_calendar_with_duplicates("[ZC-PLAN:2026-12-29-1]")
    client = CalDAVCalendarClient("https://calendar.dingtalk.com", "u", "p", "训练计划", dav_client_factory=lambda *a, **kw: fake_cal)
    spec = CalendarEventSpec(
        marker="[ZC-PLAN:2026-12-29-1]",
        summary="🏋️胸背: 卧推80×5×5 | 划船70×4×8",
        description="热身 40×10\n正式组 80×5×5 RIR2",
        start=datetime(2026, 12, 29, 19, 0, tzinfo=timezone.utc),
        end=datetime(2026, 12, 29, 20, 15, tzinfo=timezone.utc),
    )
    client.upsert_event(spec)
    assert len(fake_cal.stored) == 1
    ical_raw = fake_cal.stored[0].data
    assert "[ZC-PLAN:2026-12-29-1]" in ical_raw
    assert "BEGIN:VALARM" in ical_raw and "-PT30M" in ical_raw

def test_scale_csv_dedup_and_recent(tmp_path: Path):
    csv_path = tmp_path / "body_metrics.csv"
    scale = ZeppAndManualScaleProvider(csv_path)
    e1 = BodyMetricEntry(date="2026-12-28", source="manual", weight_kg=74.2, body_fat_pct=18.5)
    assert scale.record_entry(e1) is True
    assert scale.record_entry(e1) is False  # same date+source+weight deduplicated
    recent = scale.get_recent_entries(5)
    assert len(recent) == 1 and recent[0].weight_kg == 74.2
```

*(Include `_make_fake_calendar_with_duplicates` helper directly in the test file.)*

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_calendar_and_scale.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `calendar.py`, `scale/base.py`, and `scale/zepp_and_manual.py`**

In `calendar.py`, build VEVENTs via `icalendar.Calendar`/`Event`/`Alarm` placing `spec.marker` on line 1 of `DESCRIPTION`, clamping `SUMMARY` to 28 chars, attaching `TRIGGER:-PT30M` `DISPLAY` `VALARM`, and deduplicating any matching-marker events before saving on `upsert_event` (Review Focus #4). In `zepp_and_manual.py`, read/append `body_metrics.csv` idempotently and optionally query `zepp.db` body-composition tables if present without failing when tables don't exist yet.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_calendar_and_scale.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/providers/ tests/test_calendar_and_scale.py
git commit -m "feat: add CalDAV calendar client with VALARM dedup and scale provider"
```

---

### Task 3: Pluggable `CLIBackend` Adapter, Proposal Extractor & Session Rotation

**Files:**
- Create: `app/backends.py`
- Test: `tests/test_backends.py`

**Interfaces:**
- Consumes: `GlobalSettings`, `SessionState`
- Produces:
  - `app/backends.py`:
    - `BackendEvent(kind: Literal["session_id", "tool_call", "tool_result", "text_delta", "done", "error"], text: str = "", session_id: str | None = None, tool_name: str | None = None, raw: dict | None = None)`
    - `ExtractedProposal(summary: str, publish_watch: bool, calendar_changes: list[dict], raw_json: str)`
    - `extract_proposal_block(text: str) -> ExtractedProposal | None`
    - `should_rotate_session(session: SessionState | None, now_ts: int, max_turns: int = 25, tz_name: str = "Asia/Shanghai") -> bool`
    - `PROPOSAL_ONLY_DENY_SETTINGS: str` (exact JSON string denying `publish_training_plan` and `caldav-mcp` write tools)
    - `CLIBackend` (Protocol: `stream_turn(prompt: str, cwd: Path, session_id: str | None, tier: Literal["fast", "smart"], mode: Literal["interactive", "proposal_only"], attachments: list[Path] | None = None) -> AsyncIterator[BackendEvent]`, `health_check() -> tuple[bool, str]`)
    - `build_backend(settings: GlobalSettings) -> CLIBackend` (supports `"agy"`, `"gemini"`, `"claude"`, `"opencode"`, `"custom"`)

- [ ] **Step 1: Write the failing test in `tests/test_backends.py`**

```python
import pytest
from pathlib import Path
from app.backends import build_backend, extract_proposal_block, should_rotate_session, PROPOSAL_ONLY_DENY_SETTINGS
from app.config import GlobalSettings
from app.state import SessionState

def test_agy_command_args_interactive_vs_proposal_only(tmp_path: Path):
    backend = build_backend(GlobalSettings(cli_backend="agy"))
    cmd_bg = backend.build_command("review", session_id="sess_old", tier="smart", mode="proposal_only")
    assert "--conversation" not in cmd_bg  # isolated session for background
    assert "--settings" in cmd_bg
    assert PROPOSAL_ONLY_DENY_SETTINGS in cmd_bg
    assert "gemini-4-carbon-high" in cmd_bg

    cmd_fg = backend.build_command("推迟到明天", session_id="sess_1", tier="fast", mode="interactive")
    assert "--conversation" in cmd_fg and "sess_1" in cmd_fg
    assert "--settings" not in cmd_fg
    assert "gemini-4-hydrogen-medium" in cmd_fg

@pytest.mark.asyncio
async def test_stream_parser_tolerates_non_json_noise(tmp_path: Path):
    # Use a tiny fake executable script emitting non-JSON warning lines + valid NDJSON events
    fake_cli = tmp_path / "fake_agy.py"
    fake_cli.write_text(
        '#!/usr/bin/env python3\n'
        'print("WARNING: noisy stderr/stdout line")\n'
        'print(\'{"type":"init","session_id":"s123"}\')\n'
        'print(\'{"type":"tool_call","name":"mcp_zeppbridge_publish_training_plan"}\')\n'
        'print(\'{"type":"message","delta":"已完成同步"}\')\n'
        'print(\'{"type":"result","response":"已完成同步"}\')\n',
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)
    backend = build_backend(GlobalSettings(cli_backend="agy", agy_bin=str(fake_cli)))
    events = [e async for e in backend.stream_turn("hi", tmp_path, None, "fast", "interactive")]
    assert any(e.kind == "session_id" and e.session_id == "s123" for e in events)
    assert any(e.kind == "tool_call" and "publish_training_plan" in (e.tool_name or "") for e in events)
    assert any(e.kind == "done" and "已完成同步" in e.text for e in events)

def test_extract_proposal_block_valid_and_malformed():
    good = '复盘内容\n```proposal\n{"summary":"周四改为轻松跑","publish_watch":true,"calendar_changes":[]}\n```'
    parsed = extract_proposal_block(good)
    assert parsed is not None and parsed.summary == "周四改为轻松跑"
    bad = '复盘内容\n```proposal\n{not valid json\n```'
    assert extract_proposal_block(bad) is None  # Review Focus #2: never raises

def test_session_rotation_25_turns_and_monday():
    s = SessionState(user_id="me", session_id="s1", turn_count=25, rotated_at=1798300000)
    assert should_rotate_session(s, now_ts=1798300100, max_turns=25) is True
    # Sunday 2026-12-27 23:00 CST -> Monday 2026-12-28 00:05 CST triggers rotation
    s_sun = SessionState(user_id="me", session_id="s1", turn_count=3, rotated_at=1798383600)
    assert should_rotate_session(s_sun, now_ts=1798387500, max_turns=25) is True
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_backends.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `app/backends.py`**

Implement `SubprocessCLIBackend` supporting `agy`, `gemini`, `claude`, and `custom` templates, plus `OpenCodeHTTPBackend` (`POST /api/session/{id}/prompt` / `/synthetic` + `/wait`). For `agy`, pass `agy login --status` in `health_check()`, isolate background runs by omitting `--conversation` and adding `--settings PROPOSAL_ONLY_DENY_SETTINGS`, and append absolute paths of `attachments` into the prompt text so `agy` reads uploaded scale screenshots directly. Parse `stream-json` line-by-line tolerantly (ignoring non-JSON diagnostic lines, Review Focus #2).

- [ ] **Step 4: Run test & pre-flight check `agy` CLI locally**

Run: `uv run pytest tests/test_backends.py -v && agy login --status || true`
Expected: All `pytest` tests PASS (note `agy login --status` verifies local CLI binary status).

- [ ] **Step 5: Commit**

```bash
git add app/backends.py tests/test_backends.py
git commit -m "feat: add pluggable CLI backend adapter with proposal-only runtime deny"
```

---

### Task 4: Watch Provider (`ZeppBridge v3.4.1+` CLI Sync, Read-Only `zepp.db` & `stdio` MCP Publisher)

**Files:**
- Create: `app/providers/watch/__init__.py`, `app/providers/watch/base.py`, `app/providers/watch/zepp.py`
- Test: `tests/test_watch_zepp.py`

**Interfaces:**
- Consumes: `WatchConfig` from `app/config.py`
- Produces:
  - `app/providers/watch/base.py`: `SyncStatus(Enum: OK, LOCKED, AUTH_EXPIRED, ERROR)`, `SyncResult`, `SleepSnapshot(date: str, duration_min: int, hrv: float | None, readiness: float | None, rhr: float | None)`, `WorkoutRecord(workout_id: str, sport: str, start_ts: int, end_ts: int, duration_min: int, title: str)`, `WatchPlanEntry(date: str, sport: str, name: str, watch_synced: bool)`, `WatchProvider` (Protocol with `sync_incremental() -> SyncResult`, `get_today_sleep(today_str: str) -> SleepSnapshot | None`, `get_workouts_after(since_end_ts: int) -> list[WorkoutRecord]`, `get_active_plan(days: int = 7) -> list[WatchPlanEntry]`, `publish_training_plan() -> dict`)
  - `app/providers/watch/zepp.py`: `ZeppWatchProvider(data_dir: Path, cli_bin: str = "zeppbridge-cli", mcp_bin: str = "zeppbridge-mcp", max_detail_loops: int = 3)`

- [ ] **Step 1: Write the failing test in `tests/test_watch_zepp.py`**

```python
import sqlite3
import pytest
from pathlib import Path
from app.providers.watch.base import SyncStatus
from app.providers.watch.zepp import ZeppWatchProvider

@pytest.mark.asyncio
async def test_sync_exit_codes_0_8_4_3(tmp_path: Path):
    # Test exit code 8 on workout-details loops up to 3x and still returns SyncStatus.OK
    # Test exit code 4 on sync returns SyncStatus.LOCKED
    # Test exit code 3 on sync returns SyncStatus.AUTH_EXPIRED
    ...

def test_read_zepp_db_ignores_short_naps_and_returns_workouts(tmp_path: Path):
    db = tmp_path / "zepp.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE sleep_records (date TEXT, duration_min INTEGER, is_nap INTEGER, sleep_hrv REAL, rhr REAL);
        CREATE TABLE daily_readiness (date TEXT, score REAL);
        CREATE TABLE workouts (id TEXT, sport TEXT, start_ts INTEGER, end_ts INTEGER, duration_min INTEGER, title TEXT);
        INSERT INTO sleep_records VALUES ('2026-12-28', 25, 1, NULL, NULL);
        INSERT INTO sleep_records VALUES ('2026-12-28', 450, 0, 58.0, 52.0);
        INSERT INTO daily_readiness VALUES ('2026-12-28', 81.0);
        INSERT INTO workouts VALUES ('w1', 'strength', 1798386000, 1798388400, 40, '力量训练');
    """)
    conn.commit(); conn.close()
    provider = ZeppWatchProvider(tmp_path)
    sleep = provider.get_today_sleep("2026-12-28")
    assert sleep is not None and sleep.duration_min == 450 and sleep.readiness == 81.0
    workouts = provider.get_workouts_after(1798380000)
    assert len(workouts) == 1 and workouts[0].workout_id == "w1"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_watch_zepp.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `watch/base.py` and `watch/zepp.py`**

In `zepp.py`:
- Pass `ZEPPBRIDGE_CREDENTIAL_STORE=file` and `ZEPPBRIDGE_DATA_DIR=str(data_dir)` to subprocesses.
- Run `sync --mode incremental --json`, mapping exit `4 -> LOCKED`, `3 -> AUTH_EXPIRED`, `0 -> proceed`.
- Loop up to `max_detail_loops` running `workout-details --channel advanced --max-items 20 --json` while exit code is `8` (treating both `0` and `8` as success; also run `--channel official` when new runs arrived).
- Open `zepp.db` strictly read-only (`file:<path>?mode=ro`, `PRAGMA query_only = ON`) with schema introspection matching real `ZeppBridge` tables (filtering out naps with `is_nap = 1` or duration `< 90` min for morning sleep gating, Review Focus #3).
- Implement `publish_training_plan()` using `mcp.client.stdio.stdio_client` connecting to `zeppbridge-mcp` and invoking tool `publish_training_plan`.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_watch_zepp.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/providers/watch/ tests/test_watch_zepp.py
git commit -m "feat: add ZeppBridge v3.4.1+ watch provider with exit-code and MCP publisher"
```

---

### Task 5: Deterministic Action Executor & Live Schedule/Profile Cards

**Files:**
- Create: `app/actions.py`
- Test: `tests/test_actions.py`

**Interfaces:**
- Consumes: `UserProfile`, `StateStore`, `WatchProvider`, `CalDAVCalendarClient`, `ScaleProvider`
- Produces:
  - `app/actions.py`:
    - `ActionResult(ok: bool, status: str, message: str)`
    - `ActionExecutor(store: StateStore, users: dict[str, UserProfile], watches: dict[str, WatchProvider], calendars: dict[str, CalDAVCalendarClient], scales: dict[str, ScaleProvider])` with:
      - `approve_proposal(proposal_id: str, actor_staff_id: str) -> ActionResult`
      - `dismiss_proposal(proposal_id: str, actor_staff_id: str) -> ActionResult`
      - `mark_latest_approved_from_chat(user_id: str) -> str | None` (returns `card_out_track_id` to refresh card in-place)
      - `render_schedule_markdown(user_id: str) -> str` (60s TTL cache invalidated after any write)
      - `render_profile_markdown(user_id: str) -> str`

- [ ] **Step 1: Write the failing test in `tests/test_actions.py`**

```python
import json, pytest
from app.actions import ActionExecutor

@pytest.mark.asyncio
async def test_approve_rejects_wrong_user_and_double_click(executor_fixture):
    ex, store, watch, cal = executor_fixture
    payload = json.dumps({"summary": "微调周四有氧", "publish_watch": True, "calendar_changes": []})
    prop = store.create_proposal("me", "微调周四有氧", payload, "card_1")

    # Wrong staff_id spoof (Review Focus #1)
    bad = await ex.approve_proposal(prop.id, actor_staff_id="intruder_999")
    assert bad.ok is False and watch.publish_calls == 0

    # Valid approval
    ok = await ex.approve_proposal(prop.id, actor_staff_id="staff_001")
    assert ok.ok is True and watch.publish_calls == 1

    # Rapid double-click must not re-publish (Review Focus #1)
    dup = await ex.approve_proposal(prop.id, actor_staff_id="staff_001")
    assert dup.ok is False and watch.publish_calls == 1

@pytest.mark.asyncio
async def test_approve_records_partial_failed_when_caldav_errors(executor_fixture):
    ex, store, watch, cal = executor_fixture
    cal.fail_next = True
    payload = json.dumps({
        "summary": "改期",
        "publish_watch": True,
        "calendar_changes": [{"op": "delete", "marker": "[ZC-PLAN:2026-12-29-1]"}],
    })
    prop = store.create_proposal("me", "改期", payload, "card_2")
    res = await ex.approve_proposal(prop.id, actor_staff_id="staff_001")
    assert res.ok is False
    assert store.get_proposal(prop.id).status == "partial_failed"  # Review Focus #4
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_actions.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `app/actions.py`**

Implement `ActionExecutor`: authorize `actor_staff_id` against `users[prop.user_id].terminal.staff_id`; atomically claim proposal via `store.claim_proposal_for_publish`; execute `watch.publish_training_plan()` (when `publish_watch` is true) and `calendar.apply_changes()`; if watch succeeds and CalDAV raises, call `store.finish_proposal(prop.id, "partial_failed", str(exc))` and return clear error details; invalidate the 60s schedule cache on every write. Implement `render_schedule_markdown` and `render_profile_markdown` reading live from `watch`, `calendar`, `scale`, and `athlete_profile.md`.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_actions.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/actions.py tests/test_actions.py
git commit -m "feat: add deterministic proposal action executor and live schedule cards"
```

---

### Task 6: DingTalk Free Empty-Team Stream Terminal (`dingtalk.py`)

**Files:**
- Create: `app/providers/terminal/base.py`, `app/providers/terminal/dingtalk.py`
- Test: `tests/test_dingtalk_terminal.py`

**Interfaces:**
- Consumes: `GlobalSettings`, `UserProfile`, `StateStore`, `CLIBackend`, `ActionExecutor`
- Produces:
  - `app/providers/terminal/base.py`: `TerminalProvider` (Protocol with `send_proactive_card(user_id: str, title: str, markdown: str, proposal_id: str | None = None) -> str | None`, `send_alert(user_id: str, title: str, markdown: str) -> None`, `update_card_status(out_track_id: str, status_banner: str) -> None`)
  - `app/providers/terminal/dingtalk.py`:
    - `DingTalkAPIClient(client_id: str, client_secret: str, robot_code: str, http_client: httpx.AsyncClient | None = None)` (token caching, `create_and_deliver_card`, `stream_card_update`, `update_card_instance`, `send_oto_markdown`, `download_robot_media(download_code: str, dest: Path, max_bytes: int = 10_485_760) -> Path`)
    - `DingTalkStreamTerminal(...)` implementing `TerminalProvider` + handling incoming `ChatbotMessage` (text/voice/image), shortcut commands (`课表`/`今日`, `档案`/`体测`), Onboarding prompt injection when `athlete_profile.md` has `initialized: false`, card button callbacks (`approve:<id>`, `dismiss:<id>`), and auto-updating pending proposal card when chat stream executes `publish_training_plan`.

- [ ] **Step 1: Write the failing test in `tests/test_dingtalk_terminal.py`**

```python
import pytest
from pathlib import Path
from app.providers.terminal.dingtalk import DingTalkStreamTerminal

@pytest.mark.asyncio
async def test_unknown_staff_rejected_and_onboarding_injected(terminal_fixture):
    term, backend, api, users = terminal_fixture
    # Unknown sender rejected without invoking backend (Review Focus #5)
    await term.handle_chat_message(staff_id="unknown_99", text="你好", image_download_code=None, raw_msg={})
    assert backend.calls == 0
    assert any("未绑定" in m for m in api.sent_texts)

    # Shortcut "课表" bypasses LLM (zero quota)
    await term.handle_chat_message(staff_id="staff_001", text="课表", image_download_code=None, raw_msg={})
    assert backend.calls == 0
    assert len(api.delivered_cards) == 1

    # Fresh user with initialized: false gets Onboarding context injected (Review Focus #5)
    await term.handle_chat_message(staff_id="staff_001", text="帮我排这周计划", image_download_code=None, raw_msg={})
    assert backend.calls == 1
    assert "ONBOARDING" in backend.last_prompt

@pytest.mark.asyncio
async def test_image_download_failure_handled_gracefully(terminal_fixture):
    term, backend, api, _ = terminal_fixture
    api.fail_download = True
    await term.handle_chat_message(staff_id="staff_001", text="体脂秤截图", image_download_code="bad_code", raw_msg={})
    assert any("图片下载失败" in m for m in api.sent_texts)

@pytest.mark.asyncio
async def test_card_button_callback_updates_card_in_place(terminal_fixture):
    term, _, api, _ = terminal_fixture
    await term.handle_card_callback(staff_id="staff_001", action_value="approve:prop_1", out_track_id="track_1")
    assert api.updated_cards[-1]["out_track_id"] == "track_1"
    assert "已同步" in api.updated_cards[-1]["status"]
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_dingtalk_terminal.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `terminal/base.py` and `terminal/dingtalk.py`**

Implement `DingTalkAPIClient` (with `httpx.AsyncClient` and graceful Markdown fallback via `/v1.0/robot/oToMessages/batchSend` if interactive card delivery fails) and `DingTalkStreamTerminal` wrapping `dingtalk_stream.ChatbotHandler` & `CallbackHandler`. Acquire per-user `asyncio.Lock` around `CLIBackend.stream_turn`, rotate session per `should_rotate_session`, watch `tool_call` events for `publish_training_plan` to auto-refresh pending cards via `actions.mark_latest_approved_from_chat(user_id)`, and download images safely into `users/<user_id>/uploads/` with 10MB cap.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_dingtalk_terminal.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/providers/terminal/base.py app/providers/terminal/dingtalk.py tests/test_dingtalk_terminal.py
git commit -m "feat: add DingTalk free empty-team Stream terminal with AI cards and callbacks"
```

---

### Task 7: Debounced Sync Watcher & Single-Process Main Daemon (`watcher.py`, `main.py`)

**Files:**
- Create: `app/watcher.py`, `app/main.py`
- Test: `tests/test_watcher_and_main.py`

**Interfaces:**
- Consumes: `GlobalSettings`, `UserProfile`, `StateStore`, `WatchProvider`, `ScaleProvider`, `CLIBackend`, `TerminalProvider`, `ActionExecutor`
- Produces:
  - `app/watcher.py`:
    - `merge_workout_batches(workouts: list[WorkoutRecord], merge_gap_sec: int = 2700) -> list[list[WorkoutRecord]]`
    - `SyncWatcher(settings, users, store, watches, scales, backend, terminal, user_locks, clock=time.time)` with `run_user_cycle(user_id: str) -> str`
  - `app/main.py`: `CoachRuntime.from_root(root: Path)` with `startup_checks() -> None`, `start() -> None` (wires `APScheduler` 10-min interval + `DingTalkStreamClient`)

- [ ] **Step 1: Write the failing test in `tests/test_watcher_and_main.py`**

```python
import pytest
from app.providers.watch.base import WorkoutRecord, SleepSnapshot, SyncResult, SyncStatus
from app.watcher import merge_workout_batches

@pytest.mark.asyncio
async def test_midnight_crossing_strength_plus_cardio_merges_and_debounces(watcher_fixture):
    watcher, watch, backend, terminal, store, clock = watcher_fixture
    # Strength 23:40–00:20, Cardio 00:25–00:50 (gap = 5m < 45m, crosses midnight; Review Focus #3)
    w1 = WorkoutRecord("w1", "strength", 1798386000, 1798388400, 40, "力量")
    w2 = WorkoutRecord("w2", "running", 1798388700, 1798390200, 25, "跑步机")
    watch.workouts = [w1, w2]

    # At 00:55 (only 5m after w2 ended) -> must wait (debounce < 20m)
    clock.now = 1798390200 + 300
    assert (await watcher.run_user_cycle("me")) == "debouncing_workout"
    assert backend.calls == 0

    # At 01:11 (21m after w2 ended) -> triggers ONE combined proposal_only review
    clock.now = 1798390200 + 1260
    assert (await watcher.run_user_cycle("me")) == "workout_reviewed"
    assert backend.calls == 1
    assert backend.last_mode == "proposal_only" and backend.last_tier == "smart"
    assert "w1" in backend.last_prompt and "w2" in backend.last_prompt
    assert len(terminal.proactive_cards) == 1

    # Next cycle does not re-trigger already reviewed workouts
    clock.now += 600
    assert (await watcher.run_user_cycle("me")) == "idle"

@pytest.mark.asyncio
async def test_morning_gate_waits_30m_when_hrv_missing_then_fires(watcher_fixture):
    watcher, watch, backend, terminal, store, clock = watcher_fixture
    watch.today_sleep = SleepSnapshot(date="2026-12-28", duration_min=440, hrv=None, readiness=None, rhr=53.0)
    clock.now = 1798412400  # 07:00 CST
    assert (await watcher.run_user_cycle("me")) == "waiting_morning_metrics"
    clock.now += 1860       # 07:31 CST (>30m wait fallback)
    assert (await watcher.run_user_cycle("me")) == "morning_sent"
    assert backend.last_tier == "fast" and backend.last_mode == "proposal_only"

@pytest.mark.asyncio
async def test_auth_expired_sends_throttled_dingtalk_alert(watcher_fixture):
    watcher, watch, _, terminal, _, clock = watcher_fixture
    watch.next_sync = SyncResult(SyncStatus.AUTH_EXPIRED, "exit 3")
    assert (await watcher.run_user_cycle("me")) == "auth_expired"
    assert (await watcher.run_user_cycle("me")) == "auth_expired"
    assert len(terminal.alerts) == 1  # throttled within 12h
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_watcher_and_main.py -v`
Expected: FAIL with `ModuleNotFoundError`

- [ ] **Step 3: Implement `app/watcher.py` and `app/main.py`**

Implement `SyncWatcher` with per-user `asyncio.Lock`, `SyncStatus.LOCKED` skip, `AUTH_EXPIRED` 12h-throttled DingTalk alert, `ScaleProvider.sync_latest()`, morning report completeness gate (immediate when `sleep` + `readiness`/`hrv`; 30m wait or `10:00` local fallback), 20m quiet post-workout debounce merging `<45m` contiguous workouts across midnight, report archival to `users/<user_id>/reports/YYYY-MM-DD-{morning|workout}.md`, and `extract_proposal_block` → `StateStore.create_proposal` → `terminal.send_proactive_card`. Wire `app/main.py` with `APScheduler` (`AsyncIOScheduler`), startup `backend.health_check()` alert if `agy` is logged out, and `DingTalkStreamClient`.

- [ ] **Step 4: Run test to verify it passes**

Run: `uv run pytest tests/test_watcher_and_main.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/watcher.py app/main.py tests/test_watcher_and_main.py
git commit -m "feat: add debounced sync watcher and single-process daemon runtime"
```

---

### Task 8: End 1 Coaching Skill (`SKILL.md`, `AGENTS.md`) & FX502VM Ubuntu Deployment Bundle

**Files:**
- Create: `AGENTS.md`, symlink `GEMINI.md -> AGENTS.md`, symlink `CLAUDE.md -> AGENTS.md`
- Create: `.agents/skills/bodypilot-coach/SKILL.md`
- Create: `deploy/install_ubuntu.sh`, `deploy/bodypilot.service`, `deploy/bodypilot-vnc.service`, `deploy/mcp_config.example.json`, `deploy/agy_settings.example.json`, `README.md`
- Test: `tests/test_skill_and_deploy.py`

**Interfaces:**
- Consumes: directory layout & config keys from Tasks 1–7
- Produces: Complete portable End 1 Skill/Rules pack + ready-to-run Ubuntu 24.04 FX502VM setup & systemd units.

- [ ] **Step 1: Write the failing test in `tests/test_skill_and_deploy.py`**

```python
import json, subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

def test_skill_and_symlinks_and_mcp_naming():
    assert (ROOT / "GEMINI.md").is_symlink() and (ROOT / "GEMINI.md").resolve() == (ROOT / "AGENTS.md").resolve()
    assert (ROOT / "CLAUDE.md").is_symlink() and (ROOT / "CLAUDE.md").resolve() == (ROOT / "AGENTS.md").resolve()
    skill = (ROOT / ".agents/skills/bodypilot-coach/SKILL.md").read_text(encoding="utf-8")
    for token in ("15m 恢复跑[可跳过]", "[ZC-PLAN:", "-PT30M", "proposal", "initialized", "body_metrics.csv", "14"):
        assert token in skill

    mcp_cfg = json.loads((ROOT / "deploy/mcp_config.example.json").read_text(encoding="utf-8"))
    for name in mcp_cfg["mcpServers"]:
        assert "_" not in name  # Global Constraint: no underscores in MCP aliases

    agy_cfg = json.loads((ROOT / "deploy/agy_settings.example.json").read_text(encoding="utf-8"))
    assert "permissions" in agy_cfg and "allow" in agy_cfg["permissions"]

def test_install_script_syntax_and_fx502vm_guardrails():
    script = ROOT / "deploy/install_ubuntu.sh"
    res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    text = script.read_text(encoding="utf-8")
    for required in ("prime-select intel", "HandleLidSwitch=ignore", "consoleblank=60", "charge_control_end_threshold", "enable-linger", "ZEPPBRIDGE_CREDENTIAL_STORE=file", "zones --set hr_reserve"):
        assert required in text
    assert "nvidia-driver-550-open" not in text  # Pascal GTX 1060 forbids -open driver
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_skill_and_deploy.py -v`
Expected: FAIL (`FileNotFoundError`)

- [ ] **Step 3: Author `AGENTS.md`, `bodypilot-coach/SKILL.md`, `deploy/*`, and `README.md`**

- `AGENTS.md` + symlinks `GEMINI.md` / `CLAUDE.md`: concise cross-CLI entrypoint pointing to `.agents/skills/bodypilot-coach/SKILL.md` and `users/<user_id>/memory/`.
- `.agents/skills/bodypilot-coach/SKILL.md`: full coaching contract derived from `ZeppBridge` official `zepp-coach` (null-vs-0, daily vs workout load, WGS-84, `<=14`-char watch names, `15m 恢复跑[可跳过]` 7-day placeholder, `strength` `local_only` unified calendar, `[ZC-PLAN:YYYY-MM-DD-N]` + `<=28`-char summary + `-PT30M` `alarms`, strict `proposal` JSON block schema for background mode, 3-way strength logging, Onboarding flow when `initialized: false`, and multimodal scale/InBody screenshot extraction to `body_metrics.csv`).
- `deploy/install_ubuntu.sh`: idempotent Ubuntu 24.04 FX502VM provisioning (Node 22+, `uv`, `ZeppBridge v3.4.1+`, `agy`, `gnome-keyring`, `loginctl enable-linger`, `prime-select intel` + PCI Runtime PM, `powersave`, `HandleLidSwitch=ignore`, `consoleblank=60`, `wifi.powersave=2`, `asus-nb-wmi` 60% charge threshold check, `zeppbridge-cli zones --set hr_reserve`, `NO_PROXY`, `systemd --user` units).
- `deploy/bodypilot.service`, `deploy/bodypilot-vnc.service`, `deploy/mcp_config.example.json`, `deploy/agy_settings.example.json`, and `README.md` (with step-by-step DingTalk free empty-team bot setup, Xiaomi Calendar `calendar.dingtalk.com` setup, and 30-second WebVNC renewal guide).

- [ ] **Step 4: Run full verification suite & lint**

Run: `uv run pytest -v && uv run ruff check app tests`
Expected: All tests PASS, 0 lint errors.

- [ ] **Step 5: Commit**

```bash
git add .
git commit -m "feat: add bodypilot-coach skill, AGENTS entrypoints, and FX502VM deploy bundle"
```
