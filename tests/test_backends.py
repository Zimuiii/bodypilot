from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.backends import (
    PROPOSAL_ONLY_DENY_SETTINGS,
    build_backend,
    extract_proposal_block,
    should_rotate_session,
)
from app.config import GlobalSettings
from app.state import SessionState


def test_agy_command_args_interactive_vs_proposal_only():
    backend = build_backend(GlobalSettings(cli_backend="agy"))
    cmd_bg = backend.build_command(
        "review", session_id="sess_old", tier="smart", mode="proposal_only"
    )
    assert "--conversation" not in cmd_bg
    assert "--settings" in cmd_bg
    assert PROPOSAL_ONLY_DENY_SETTINGS in cmd_bg
    assert "gemini-4-carbon-high" in cmd_bg

    cmd_fg = backend.build_command(
        "推迟到明天", session_id="sess_1", tier="fast", mode="interactive"
    )
    assert "--conversation" in cmd_fg
    assert "sess_1" in cmd_fg
    assert "--settings" not in cmd_fg
    assert "gemini-4-hydrogen-medium" in cmd_fg


def test_alternate_cli_backends_build_commands():
    gem = build_backend(GlobalSettings(cli_backend="gemini"))
    cmd_g = gem.build_command("hi", session_id="s1", tier="fast", mode="interactive")
    assert "gemini-2.5-flash" in cmd_g and "--resume" in cmd_g

    cl = build_backend(GlobalSettings(cli_backend="claude"))
    cmd_c = cl.build_command("hi", session_id=None, tier="smart", mode="proposal_only")
    assert "--disallowedTools" in cmd_c

    cust = build_backend(
        GlobalSettings(
            cli_backend="custom",
            custom_cli_cmd_template='my-cli --prompt "{prompt}"',
        )
    )
    cmd_u = cust.build_command("hello", session_id=None, tier="fast", mode="interactive")
    assert cmd_u[:2] == ["my-cli", "--prompt"]


@pytest.mark.asyncio
async def test_stream_parser_tolerates_non_json_noise(tmp_path: Path):
    fake_cli = tmp_path / "fake_agy.py"
    fake_cli.write_text(
        "#!/usr/bin/env python3\n"
        'print("WARNING: noisy stdout line")\n'
        'print(\'{"type":"init","session_id":"s123"}\')\n'
        'print(\'{"type":"tool_call","name":"mcp_zeppbridge_publish_training_plan"}\')\n'
        'print(\'{"type":"message","delta":"已完成"}\')\n'
        'print(\'{"type":"message","delta":"同步"}\')\n'
        'print(\'{"type":"result","response":"已完成同步"}\')\n',
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)
    backend = build_backend(GlobalSettings(cli_backend="agy", agy_bin=str(fake_cli)))
    events = [e async for e in backend.stream_turn("hi", tmp_path, None, "fast", "interactive")]
    assert any(e.kind == "session_id" and e.session_id == "s123" for e in events)
    assert any(
        e.kind == "tool_call" and "publish_training_plan" in (e.tool_name or "") for e in events
    )
    assert any(e.kind == "done" and "已完成同步" in e.text for e in events)


def test_extract_proposal_block_valid_and_malformed():
    good = (
        "复盘内容\n```proposal\n"
        '{"summary":"周四改为轻松跑","publish_watch":true,"calendar_changes":[]}\n```'
    )
    parsed = extract_proposal_block(good)
    assert parsed is not None
    assert parsed.summary == "周四改为轻松跑"
    assert parsed.publish_watch is True

    bad = "复盘内容\n```proposal\n{not valid json\n```"
    assert extract_proposal_block(bad) is None


def test_session_rotation_25_turns_and_monday():
    tz = ZoneInfo("Asia/Shanghai")
    sun_23 = int(datetime(2026, 12, 27, 23, 0, tzinfo=tz).timestamp())
    mon_00 = int(datetime(2026, 12, 28, 0, 5, tzinfo=tz).timestamp())
    mon_12 = int(datetime(2026, 12, 28, 12, 0, tzinfo=tz).timestamp())

    s_turns = SessionState(user_id="me", session_id="s1", turn_count=25, rotated_at=mon_00)
    assert should_rotate_session(s_turns, now_ts=mon_12, max_turns=25) is True

    s_same_day = SessionState(user_id="me", session_id="s1", turn_count=3, rotated_at=mon_00)
    assert should_rotate_session(s_same_day, now_ts=mon_12, max_turns=25) is False

    s_sun = SessionState(user_id="me", session_id="s1", turn_count=3, rotated_at=sun_23)
    assert should_rotate_session(s_sun, now_ts=mon_00, max_turns=25) is True
