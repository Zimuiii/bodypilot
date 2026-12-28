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
        rec.record_proposal_outcome(profile, proposal_id="p1", status="dismissed", source="card")
        is False
    )


def test_has_proposal_fence():
    assert has_proposal_fence("text\n```proposal\n{}\n```") is True
    assert has_proposal_fence("normal morning report") is False


def test_collector_captures_args_preview_for_agy_single_step_done_and_claude_tool_use():
    from app.backends import SubprocessCLIBackend

    agy_line = json.dumps(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "state": "DONE",
                "tool_name": "call_mcp_tool",
                "tool_info": {
                    "server": "zeppbridge",
                    "tool": "get_baselines",
                    "parameters": {"server": "zeppbridge", "tool": "get_baselines", "days": 28},
                },
            },
        }
    )
    claude_line = json.dumps(
        {
            "type": "assistant",
            "message": {
                "usage": {"input_tokens": 800, "output_tokens": 50},
                "content": [
                    {
                        "type": "tool_use",
                        "name": "mcp__caldav-mcp__list_events",
                        "input": {"days": 7, "calendar": "训练计划"},
                    }
                ],
            },
        }
    )

    c_agy = TurnTraceCollector()
    for ev in SubprocessCLIBackend._parse_stream_line(agy_line):
        c_agy.observe(ev)
    assert len(c_agy.tool_steps) == 1
    assert c_agy.tool_steps[0]["tool"] == "zeppbridge/get_baselines"
    assert c_agy.tool_steps[0]["ok"] is True
    assert c_agy.tool_steps[0]["args_preview"] is not None
    assert '"days":28' in c_agy.tool_steps[0]["args_preview"]

    c_claude = TurnTraceCollector()
    for ev in SubprocessCLIBackend._parse_stream_line(claude_line):
        c_claude.observe(ev)
    assert len(c_claude.tool_steps) == 1
    assert c_claude.tool_steps[0]["tool"] == "mcp__caldav-mcp__list_events"
    assert c_claude.tool_steps[0]["args_preview"] is not None
    assert '"days":7' in c_claude.tool_steps[0]["args_preview"]
    assert c_claude.usage == {"input_tokens": 800, "output_tokens": 50}


def test_cleanup_expired_traces_handles_symlinked_dir_and_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    tz = ZoneInfo("Asia/Shanghai")
    now_ts = datetime(2026, 12, 28, 12, 0, tzinfo=tz).timestamp()
    real_dir = tmp_path / "real_traces"
    real_dir.mkdir()
    victim = real_dir / "2026-10-01.jsonl"
    victim.write_text("{}\n", encoding="utf-8")
    link_dir = tmp_path / "symlink_traces"
    os.symlink(real_dir, link_dir)

    rec = TraceRecorder(tmp_path, enabled=True, retention_days=30, clock=lambda: now_ts)
    assert rec.cleanup_expired_traces(link_dir, now_ts=now_ts, tz_name="Asia/Shanghai") == 0
    assert victim.exists()

    def _deny_is_dir(self: Path) -> bool:
        raise PermissionError("access denied")

    monkeypatch.setattr(Path, "is_dir", _deny_is_dir)
    assert rec.cleanup_expired_traces(real_dir, now_ts=now_ts, tz_name="Asia/Shanghai") == 0
