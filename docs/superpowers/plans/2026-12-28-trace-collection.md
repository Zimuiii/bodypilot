# BodyPilot Lightweight Trace Collection Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add silent, zero-dependency, per-user daily JSONL trace collection (`users/<user_id>/traces/YYYY-MM-DD.jsonl`) covering foreground chats, background morning/workout turns, and proposal approval/dismissal outcomes.

**Architecture:** Introduce a pure-stdlib `app/traces.py` module (`compute_skill_sha`, `extract_usage`, `TurnTraceCollector`, `TraceRecorder`) and inject an optional `trace_recorder: TraceRecorder | None = None` into `SyncWatcher`, `DingTalkStreamTerminal`, and `ActionExecutor`, wired in `CoachRuntime.from_root`. All existing `CLIBackend` signatures, `state/bodypilot.db` tables, and existing unit tests remain untouched and backwards-compatible.

**Tech Stack:** Python 3.12+ standard library (`json`, `hashlib`, `datetime`, `zoneinfo`, `pathlib`, `time`, `uuid`), Pydantic Settings (`app/config.py`), `pytest` + `pytest-asyncio`, `ruff`.

**Spec:** [docs/superpowers/specs/2026-12-28-trace-collection-design.md](../specs/2026-12-28-trace-collection-design.md)

## Global Constraints

- Zero new third-party dependencies (standard library only).
- Do not modify `state/bodypilot.db` schema or `CLIBackend` protocol method signatures.
- Storage path: `users/<user_id>/traces/YYYY-MM-DD.jsonl`, dated by `profile.timezone`; ignore `users/*/traces/` in `.gitignore`.
- Config flags in `GlobalSettings` & `.env.example`: `TRACE_ENABLED=true`, `TRACE_RETENTION_DAYS=30` (`ge=0`; `0` disables automatic deletion).
- Never persist per-token `text_delta` chunks; truncate `args_preview` to at most 300 chars; record `attachments` as bare filenames (`Path.name`).
- Any `OSError` during trace write or retention cleanup must be logged as a warning and never break chat replies, background reports, or proposal actions.

## Review Focus

1. **Read-only or unwritable `traces_dir`**: When `record_turn` or `record_proposal_outcome` hits `OSError`, it logs a warning and returns cleanly without aborting chat replies, background reports, or proposal actions (pinned in Task 1 & Task 2 tests).
2. **Symlinks and unrelated/malformed filenames during retention cleanup**: `cleanup_expired_traces` must delete only regular files matching valid `YYYY-MM-DD.jsonl` older than `retention_days`, skipping symlinks and non-matching filenames (pinned in Task 1 test).
3. **Errored or aborted turns (`ev.kind == "error"` or raised exception)**: `watcher.py` and `dingtalk.py` must still persist a `turn` record containing `error` and any `tool_steps` collected before failure (pinned in Task 2 tests).
4. **Malformed ```` ```proposal ```` JSON vs normal no-proposal turn**: `proposal_parsed` must be `False` when a ```` ```proposal ```` fence exists but fails JSON/schema parsing, `True` when parsed, and `None` when no fence was emitted (pinned in Task 2 test).
5. **Chat-approved proposals**: Approving the latest pending proposal via chat (`mark_latest_approved_from_chat`) must record `proposal_outcome` (`status="approved"`, `source="chat"`) without changing the existing `str | None` return value of `mark_latest_approved_from_chat` (pinned in Task 2 test).

---

### Task 1: Config, `.gitignore`, and Core `app/traces.py` Module

**Files:**
- Modify: `app/config.py:44-58` (`GlobalSettings`) and `app/config.py:114-142` (`UserProfile`)
- Modify: `.env.example:27-38`
- Modify: `.gitignore:1-14`
- Create: `app/traces.py`
- Create: `tests/test_traces.py`

**Interfaces:**
- Consumes: `app.backends.BackendEvent`, `app.config.GlobalSettings`, `app.config.UserProfile`
- Produces:
  - `GlobalSettings.trace_enabled: bool` (default `True`)
  - `GlobalSettings.trace_retention_days: int` (default `30`, `ge=0`)
  - `UserProfile.traces_dir -> Path` (`self.root_dir / "traces"`)
  - `app.traces.compute_skill_sha(root_dir: Path) -> str`
  - `app.traces.extract_usage(raw: dict[str, Any] | None) -> dict[str, int] | None`
  - `app.traces.has_proposal_fence(text: str) -> bool`
  - `app.traces.TurnTraceCollector` (`observe(event)`, `duration_ms() -> int`, `resolved_response() -> str`, attributes `session_id`, `tool_steps`, `usage`, `error`)
  - `app.traces.TraceRecorder(root_dir: Path, enabled: bool = True, retention_days: int = 30, clock: Callable[[], float] = time.time)` with `record_turn(...) -> str | None`, `record_proposal_outcome(...) -> bool`, `cleanup_expired_traces(traces_dir: Path, now_ts: float | None = None, tz_name: str = "Asia/Shanghai") -> int`

- [ ] **Step 1: Write failing unit tests in `tests/test_traces.py`**

```python
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.backends import BackendEvent
from app.config import GlobalSettings, TerminalConfig, UserProfile
from app.traces import (
    TraceRecorder,
    TurnTraceCollector,
    compute_skill_sha,
    extract_usage,
    has_proposal_fence,
)


def _make_profile(tmp_path: Path, tz: str = "Asia/Shanghai") -> UserProfile:
    u_dir = tmp_path / "users" / "me"
    (u_dir / "memory").mkdir(parents=True, exist_ok=True)
    return UserProfile(
        user_id="me",
        timezone=tz,
        root_dir=u_dir,
        terminal=TerminalConfig(staff_id="staff_001"),
    )


def test_config_trace_defaults_and_traces_dir(tmp_path: Path):
    settings = GlobalSettings(_env_file=None)
    assert settings.trace_enabled is True
    assert settings.trace_retention_days == 30

    profile = _make_profile(tmp_path)
    assert profile.traces_dir == tmp_path / "users" / "me" / "traces"


def test_compute_skill_sha_changes_on_edit_and_handles_missing(tmp_path: Path):
    sha_empty = compute_skill_sha(tmp_path)
    assert len(sha_empty) == 12

    (tmp_path / "AGENTS.md").write_text("v1", encoding="utf-8")
    skill_path = tmp_path / ".agents" / "skills" / "bodypilot-coach" / "SKILL.md"
    skill_path.parent.mkdir(parents=True)
    skill_path.write_text("skill v1", encoding="utf-8")
    sha1 = compute_skill_sha(tmp_path)
    assert len(sha1) == 12
    assert sha1 != sha_empty

    skill_path.write_text("skill v2", encoding="utf-8")
    sha2 = compute_skill_sha(tmp_path)
    assert sha2 != sha1


def test_extract_usage_normalizes_agy_claude_and_openai_shapes():
    assert extract_usage(None) is None
    assert extract_usage({"event": "result", "result": {"status": "SUCCESS"}}) is None

    claude_raw = {
        "type": "result",
        "usage": {
            "input_tokens": 1200,
            "cache_read_input_tokens": 900,
            "cache_creation_input_tokens": 100,
            "output_tokens": 350,
        },
    }
    assert extract_usage(claude_raw) == {
        "input_tokens": 1200,
        "cache_read_tokens": 900,
        "cache_creation_tokens": 100,
        "output_tokens": 350,
    }

    openai_nested = {
        "event": "result",
        "result": {
            "usage": {
                "prompt_tokens": 2000,
                "prompt_cache_hit_tokens": 1500,
                "completion_tokens": 400,
                "total_tokens": 2400,
            }
        },
    }
    assert extract_usage(openai_nested) == {
        "input_tokens": 2000,
        "cache_read_tokens": 1500,
        "output_tokens": 400,
        "total_tokens": 2400,
    }


def test_collector_deduplicates_tool_steps_truncates_args_and_skips_delta_noise():
    c = TurnTraceCollector()
    big_args = {"payload": "x" * 500}
    c.observe(BackendEvent(kind="session_id", session_id="sess_1"))
    c.observe(
        BackendEvent(
            kind="tool_call",
            tool_name="zeppbridge/get_training_context",
            raw={"step_update": {"tool_info": {"parameters": big_args}}},
        )
    )
    c.observe(
        BackendEvent(
            kind="tool_result",
            tool_name="zeppbridge/get_training_context",
            tool_ok=False,
            raw={"step_update": {"tool_info": {"error": "db locked"}}},
        )
    )
    c.observe(BackendEvent(kind="text_delta", text="你"))
    c.observe(BackendEvent(kind="text_delta", text="好"))
    c.observe(
        BackendEvent(
            kind="done",
            text="你好",
            raw={"usage": {"input_tokens": 500, "output_tokens": 20}},
        )
    )

    assert c.session_id == "sess_1"
    assert len(c.tool_steps) == 1
    step = c.tool_steps[0]
    assert step["tool"] == "zeppbridge/get_training_context"
    assert step["ok"] is False
    assert step["error"] == "db locked"
    assert len(step["args_preview"]) <= 300
    assert c.resolved_response() == "你好"
    assert c.usage == {"input_tokens": 500, "output_tokens": 20}


def test_trace_recorder_writes_turn_and_outcome_and_respects_disabled(tmp_path: Path):
    tz = ZoneInfo("Asia/Shanghai")
    fixed_ts = datetime(2026, 12, 28, 20, 15, 0, tzinfo=tz).timestamp()
    profile = _make_profile(tmp_path)

    disabled = TraceRecorder(tmp_path, enabled=False, clock=lambda: fixed_ts)
    c = TurnTraceCollector()
    c.observe(BackendEvent(kind="done", text="ok"))
    assert (
        disabled.record_turn(
            profile,
            trigger="morning",
            mode="proposal_only",
            tier="fast",
            backend="agy",
            model="m-fast",
            prompt="hello",
            collector=c,
        )
        is None
    )
    assert not profile.traces_dir.exists()

    rec = TraceRecorder(tmp_path, enabled=True, retention_days=30, clock=lambda: fixed_ts)
    tid = rec.record_turn(
        profile,
        trigger="workout",
        mode="proposal_only",
        tier="smart",
        backend="agy",
        model="m-smart",
        prompt="[AUTO_WORKOUT_REVIEW] ...",
        collector=c,
        attachments=[tmp_path / "users" / "me" / "uploads" / "upload_1.jpg"],
        proposal_id="prop_123",
        proposal_parsed=True,
    )
    assert tid is not None and tid.startswith("tr_")
    ok = rec.record_proposal_outcome(
        profile,
        proposal_id="prop_123",
        status="approved",
        source="card",
        detail="ok",
    )
    assert ok is True

    trace_file = profile.traces_dir / "2026-12-28.jsonl"
    lines = [json.loads(ln) for ln in trace_file.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2
    assert lines[0]["event_type"] == "turn"
    assert lines[0]["attachments"] == ["upload_1.jpg"]
    assert lines[0]["proposal_id"] == "prop_123"
    assert lines[0]["proposal_parsed"] is True
    assert len(lines[0]["skill_sha"]) == 12
    assert lines[1]["event_type"] == "proposal_outcome"
    assert lines[1]["proposal_id"] == "prop_123"
    assert lines[1]["status"] == "approved"
    assert lines[1]["source"] == "card"


def test_cleanup_expired_traces_skips_symlinks_and_non_date_files(tmp_path: Path):
    tz = ZoneInfo("Asia/Shanghai")
    now_ts = datetime(2026, 12, 28, 12, 0, tzinfo=tz).timestamp()
    traces_dir = tmp_path / "traces"
    traces_dir.mkdir()

    old_file = traces_dir / "2026-11-20.jsonl"
    old_file.write_text("{}\n", encoding="utf-8")
    keep_file = traces_dir / "2026-12-20.jsonl"
    keep_file.write_text("{}\n", encoding="utf-8")
    unrelated = traces_dir / "notes.txt"
    unrelated.write_text("keep", encoding="utf-8")
    bad_date = traces_dir / "2026-99-99.jsonl"
    bad_date.write_text("keep", encoding="utf-8")
    target = tmp_path / "external.jsonl"
    target.write_text("do not delete", encoding="utf-8")
    symlink_old = traces_dir / "2026-10-01.jsonl"
    os.symlink(target, symlink_old)

    rec = TraceRecorder(tmp_path, enabled=True, retention_days=30, clock=lambda: now_ts)
    removed = rec.cleanup_expired_traces(traces_dir, now_ts=now_ts, tz_name="Asia/Shanghai")

    assert removed == 1
    assert not old_file.exists()
    assert keep_file.exists()
    assert unrelated.exists()
    assert bad_date.exists()
    assert symlink_old.is_symlink()
    assert target.exists()


def test_trace_recorder_swallows_write_oserror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    profile = _make_profile(tmp_path)
    rec = TraceRecorder(tmp_path, enabled=True)
    c = TurnTraceCollector()
    c.observe(BackendEvent(kind="done", text="hi"))

    def _boom(*args, **kwargs):
        raise PermissionError("read-only filesystem")

    monkeypatch.setattr(Path, "open", _boom)
    assert (
        rec.record_turn(
            profile,
            trigger="chat",
            mode="interactive",
            tier="smart",
            backend="agy",
            model="m",
            prompt="hi",
            collector=c,
        )
        is None
    )
    assert (
        rec.record_proposal_outcome(
            profile, proposal_id="p1", status="dismissed", source="card"
        )
        is False
    )


def test_has_proposal_fence():
    assert has_proposal_fence("text\n```proposal\n{}\n```") is True
    assert has_proposal_fence("normal morning report") is False
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_traces.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'app.traces'`

- [ ] **Step 3: Update `app/config.py`, `.env.example`, `.gitignore`, and implement `app/traces.py`**

- In `app/config.py`: add `trace_enabled: bool = True` and `trace_retention_days: int = Field(default=30, ge=0)` to `GlobalSettings`; add `@property def traces_dir(self) -> Path: return self.root_dir / "traces"` to `UserProfile`.
- In `.env.example`: add `TRACE_ENABLED=true` and `TRACE_RETENTION_DAYS=30`.
- In `.gitignore`: add `users/*/traces/`.
- In `app/traces.py`: implement `compute_skill_sha`, `extract_usage`, `has_proposal_fence`, `TurnTraceCollector`, and `TraceRecorder` matching the Interfaces block above. Keep `args_preview` <= 300 chars (append `...` when truncated), normalize `error` strings cleanly, use `json.dumps(..., ensure_ascii=False, separators=(",", ":"))` for compact single-line JSONL, and catch `OSError` with `logger.warning`.

- [ ] **Step 4: Run tests and lint to verify Task 1 passes**

Run: `uv run pytest tests/test_traces.py -v && uv run ruff check app/config.py app/traces.py tests/test_traces.py`
Expected: All tests in `tests/test_traces.py` PASS, `ruff` reports 0 errors.

- [ ] **Step 5: Commit Task 1**

```bash
git add app/config.py app/traces.py .env.example .gitignore tests/test_traces.py docs/superpowers/specs/2026-12-28-trace-collection-design.md docs/superpowers/plans/2026-12-28-trace-collection.md
git commit -m "feat: add lightweight JSONL trace recorder module and config"
```

---

### Task 2: Wire `TraceRecorder` into `backends`, `state`, `actions`, `watcher`, and `dingtalk`

**Files:**
- Modify: `app/backends.py` (add `resolve_backend_model(settings, tier) -> str`)
- Modify: `app/state.py:249-265` (add `approve_latest_pending_from_chat_record` while preserving `approve_latest_pending_from_chat`)
- Modify: `app/actions.py:124-245` (inject optional `trace_recorder`, emit `proposal_outcome` on `approved`, `dismissed`, `partial_failed`, and chat-approved)
- Modify: `app/watcher.py:42-115, 195-210` (inject optional `trace_recorder`, record `turn` on success/error with `proposal_id` & tri-state `proposal_parsed`, call `cleanup_expired_traces`)
- Modify: `app/providers/terminal/dingtalk.py:300-335, 610-725` (inject optional `trace_recorder`, record `turn` on interactive success/error/exception)
- Create: `tests/test_trace_wiring.py`

**Interfaces:**
- Consumes: Task 1's `TraceRecorder`, `TurnTraceCollector`, `has_proposal_fence`, `UserProfile.traces_dir`
- Produces:
  - `app.backends.resolve_backend_model(settings: GlobalSettings, tier: Literal["fast", "smart"]) -> str`
  - `StateStore.approve_latest_pending_from_chat_record(user_id: str) -> tuple[str, str | None] | None`
  - Optional `trace_recorder: TraceRecorder | None = None` on `ActionExecutor.__init__`, `SyncWatcher.__init__`, and `DingTalkStreamTerminal.__init__`

- [ ] **Step 1: Write failing wiring tests in `tests/test_trace_wiring.py`**

Write tests asserting:
1. `test_watcher_records_workout_turn_with_proposal_and_cleanup`: running a workout review writes 1 `turn` JSONL line with `trigger="workout"`, `mode="proposal_only"`, `tier="smart"`, `proposal_id` matching `store.get_latest_pending_proposal("me").id`, `proposal_parsed=True`, `tool_steps` captured, and cleans up an expired trace file in the same cycle.
2. `test_watcher_distinguishes_malformed_proposal_vs_no_proposal`: morning report with plain text yields `proposal_parsed=None`, whereas a report containing invalid ```` ```proposal\n{bad}\n``` ```` yields `proposal_parsed=False` and `proposal_id=None`.
3. `test_watcher_records_turn_even_on_backend_error`: when backend yields `BackendEvent(kind="error", text="timeout")`, `_run_proposal_turn` still writes a `turn` line with `error="timeout"` before raising `RuntimeError`.
4. `test_actions_records_proposal_outcomes_for_approve_dismiss_partial_failed_and_chat`:
   - `approve_proposal` success writes `proposal_outcome` (`status="approved"`, `source="card"`).
   - `dismiss_proposal` writes `proposal_outcome` (`status="dismissed"`, `source="card"`).
   - `approve_proposal` with invalid payload / CalDAV failure writes `proposal_outcome` (`status="partial_failed"`, `source="card"`).
   - `mark_latest_approved_from_chat` keeps returning `card_out_track_id` AND writes `proposal_outcome` (`status="approved"`, `source="chat"`).
5. `test_dingtalk_chat_records_turn_on_success_and_error`:
   - normal interactive reply with tool calls + image attachment writes `turn` with `trigger="chat"`, `mode="interactive"`, `attachments=[filename]`, `tool_steps`, `response`.
   - backend error / raised exception still delivers error message to user AND writes a `turn` line with `error` set.
   - trace write `OSError` does not break DingTalk reply delivery.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest tests/test_trace_wiring.py -v`
Expected: FAIL (`TypeError` for unexpected `trace_recorder` keyword argument)

- [ ] **Step 3: Implement wiring across `backends.py`, `state.py`, `actions.py`, `watcher.py`, and `dingtalk.py`**

- `app/backends.py`: add `resolve_backend_model(settings: GlobalSettings, tier: Literal["fast", "smart"]) -> str` and call it from `SubprocessCLIBackend._model_for`.
- `app/state.py`: extract `approve_latest_pending_from_chat_record(self, user_id: str) -> tuple[str, str | None] | None`; keep `approve_latest_pending_from_chat` delegating to it.
- `app/actions.py`: accept `trace_recorder: TraceRecorder | None = None`; emit `record_proposal_outcome` on `approved`, `dismissed`, all three `partial_failed` branches, and inside `mark_latest_approved_from_chat`.
- `app/watcher.py`: accept `trace_recorder: TraceRecorder | None = None`; wrap `_run_proposal_turn` with `TurnTraceCollector`, compute `proposal_parsed = (proposal is not None) if has_proposal_fence(report_body) else None`, record in both normal and error paths; call `cleanup_expired_traces` in `run_user_cycle`.
- `app/providers/terminal/dingtalk.py`: accept `trace_recorder: TraceRecorder | None = None`; wrap `handle_chat_message` streaming with `TurnTraceCollector` and record `turn` in `finally` (or after finalizing reply) with `trigger="chat"`, `mode="interactive"`, `tier="smart"`, `attachments`, `error`.

- [ ] **Step 4: Run new and existing tests to verify Task 2 passes**

Run: `uv run pytest tests/test_trace_wiring.py tests/test_watcher_and_main.py tests/test_actions.py tests/test_dingtalk_terminal.py -v`
Expected: All PASS.

- [ ] **Step 5: Commit Task 2**

```bash
git add app/backends.py app/state.py app/actions.py app/watcher.py app/providers/terminal/dingtalk.py tests/test_trace_wiring.py
git commit -m "feat: wire trace recorder into watcher, dingtalk terminal, and actions"
```

---

### Task 3: Wire `CoachRuntime.from_root`, Integration Test, Docs, and Full Verification

**Files:**
- Modify: `app/main.py:88-140` (`CoachRuntime.from_root`)
- Modify: `tests/test_trace_wiring.py` (add `CoachRuntime.from_root` wiring test)
- Modify: `README.md` (briefly mention `users/<user_id>/traces/` in architecture/features)

**Interfaces:**
- Consumes: Task 1's `TraceRecorder`, `GlobalSettings.trace_enabled`, `GlobalSettings.trace_retention_days`; Task 2's optional `trace_recorder` constructor args on `ActionExecutor`, `DingTalkStreamTerminal`, `SyncWatcher`.
- Produces: `CoachRuntime.from_root(root_dir)` instantiates one shared `TraceRecorder` from `settings` and passes it to `actions`, `terminal`, and `watcher`.

- [ ] **Step 1: Write failing test for `CoachRuntime.from_root` trace wiring in `tests/test_trace_wiring.py`**

Assert that `CoachRuntime.from_root(tmp_path)` constructs a `TraceRecorder` matching `.env` (`TRACE_ENABLED`, `TRACE_RETENTION_DAYS`) and attaches the exact same instance to `runtime.watcher.trace_recorder`, `runtime.terminal.trace_recorder`, and `runtime.terminal.actions.trace_recorder`.

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/test_trace_wiring.py::test_coach_runtime_wires_trace_recorder_from_env -v`
Expected: FAIL (`runtime.watcher.trace_recorder is None`)

- [ ] **Step 3: Wire `TraceRecorder` in `app/main.py` and update `README.md`**

- In `app/main.py` `CoachRuntime.from_root`: instantiate `trace_recorder = TraceRecorder(root_dir=root_dir, enabled=settings.trace_enabled, retention_days=settings.trace_retention_days)` and pass it into `ActionExecutor`, `DingTalkStreamTerminal`, and `SyncWatcher`.
- In `README.md`: add one concise line noting optional daily JSONL traces under `users/<user_id>/traces/`.

- [ ] **Step 4: Run full project test suite and linter**

Run: `uv run pytest -v && uv run ruff check app tests`
Expected: Entire test suite passes with 0 failures and `ruff` reports 0 errors.

- [ ] **Step 5: Commit Task 3**

```bash
git add app/main.py README.md tests/test_trace_wiring.py
git commit -m "feat: enable trace recorder in CoachRuntime and document traces"
```
