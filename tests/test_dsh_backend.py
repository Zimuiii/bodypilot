from __future__ import annotations

import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from app.actions import ActionResult
from app.backends import (
    SubprocessCLIBackend,
    build_backend,
    dsh_model_supports_vision,
    find_dsh_forbidden_env_keys,
    resolve_backend_model,
    should_isolate_vision_turn,
)
from app.config import GlobalSettings, TerminalConfig, UserProfile
from app.providers.terminal.dingtalk import DingTalkStreamTerminal
from app.state import StateStore
from app.traces import TraceRecorder, extract_usage

ROOT = Path(__file__).resolve().parents[1]


def _write_executable(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def test_dsh_command_flag_ordering_and_proposal_session_isolation(tmp_path: Path):
    rt_patch = tmp_path / "runtime.yml"
    rt_patch.write_text("[]\n", encoding="utf-8")
    mcp_patch = tmp_path / "mcp.yml"
    mcp_patch.write_text("[]\n", encoding="utf-8")

    settings = GlobalSettings(
        _env_file=None,
        cli_backend="dsh",
        dsh_bin="/usr/local/bin/dsh",
        dsh_runtime_patch=str(rt_patch),
        dsh_mcp_patch=str(mcp_patch),
    )
    backend = build_backend(settings, root_dir=tmp_path)

    # Interactive with session_id: launcher flags (--profile, --patch) MUST precede --json
    cmd_fg = backend.build_command(
        "sensitive prompt text", session_id="session-abc", tier="smart", mode="interactive"
    )
    assert cmd_fg[0] == "/usr/local/bin/dsh"
    assert cmd_fg[1:3] == ["--profile", "headless"]
    json_idx = cmd_fg.index("--json")
    patch_indices = [i for i, tok in enumerate(cmd_fg) if tok == "--patch"]
    assert len(patch_indices) == 2
    assert all(i < json_idx for i in patch_indices)
    assert str(rt_patch) in cmd_fg[:json_idx]
    assert str(mcp_patch) in cmd_fg[:json_idx]
    assert "--permission-mode" in cmd_fg[json_idx:]
    assert "workspace-write" in cmd_fg[json_idx:]
    assert "--approval-policy" in cmd_fg[json_idx:]
    assert "never" in cmd_fg[json_idx:]
    assert "--session-id" in cmd_fg[json_idx:]
    assert "session-abc" in cmd_fg[json_idx:]
    assert cmd_fg[-1] == "-"
    # Prompt MUST go over stdin, never argv
    assert "sensitive prompt text" not in cmd_fg

    # proposal_only MUST omit --session-id even when one is passed
    cmd_bg = backend.build_command(
        "review", session_id="session-old", tier="fast", mode="proposal_only"
    )
    assert "--session-id" not in cmd_bg
    assert cmd_bg[-1] == "-"

    # Missing optional MCP patch file is omitted cleanly from argv
    mcp_patch.unlink()
    cmd_no_mcp = backend.build_command("hi", session_id=None, tier="fast", mode="interactive")
    assert cmd_no_mcp.count("--patch") == 1


@pytest.mark.asyncio
async def test_dsh_stateful_ndjson_stream_stdin_env_and_usage(tmp_path: Path):
    env_dump = tmp_path / "env_dump.json"
    stdin_dump = tmp_path / "stdin_dump.txt"
    fake_dsh = _write_executable(
        tmp_path / "fake_dsh.py",
        f"""
import json, os, sys
from pathlib import Path

Path({str(stdin_dump)!r}).write_text(sys.stdin.read(), encoding="utf-8")
Path({str(env_dump)!r}).write_text(json.dumps({{
    "DSH_HOME": os.environ.get("DSH_HOME"),
    "DSH_AGENTS_HOME": os.environ.get("DSH_AGENTS_HOME"),
    "DSH_TELEMETRY_DISABLED": os.environ.get("DSH_TELEMETRY_DISABLED"),
    "BODYPILOT_DSH_PROVIDER": os.environ.get("BODYPILOT_DSH_PROVIDER"),
    "BODYPILOT_DSH_MODEL": os.environ.get("BODYPILOT_DSH_MODEL"),
    "BODYPILOT_DSH_USE_ACCOUNT": os.environ.get("BODYPILOT_DSH_USE_ACCOUNT"),
    "BODYPILOT_DSH_ENABLE_WEB": os.environ.get("BODYPILOT_DSH_ENABLE_WEB"),
    "BODYPILOT_DSH_MODE": os.environ.get("BODYPILOT_DSH_MODE"),
    "BODYPILOT_DSH_USER_ID": os.environ.get("BODYPILOT_DSH_USER_ID"),
    "DEEPSEEK_API_KEY": os.environ.get("DEEPSEEK_API_KEY"),
    "HTTPS_PROXY": os.environ.get("HTTPS_PROXY"),
}}), encoding="utf-8")

print(json.dumps({{"type":"session","sessionId":"session-dsh-42","cwd":"{tmp_path}"}}))
print(json.dumps({{"type":"thinking","text":"SECRET_INTERNAL_REASONING"}}))
print(json.dumps({{"type":"status","phase":"turn_start","turn":1}}))
print(json.dumps({{
    "type":"tool_call","callId":"call_1",
    "tool":"mcp__zeppbridge__publish_training_plan","input":{{"confirm":True}}
}}))
print(json.dumps({{
    "type":"tool_result","callId":"call_1","status":"completed","result":"published"
}}))
print(json.dumps({{
    "type":"status","phase":"step_end","turn":1,"step":1,
    "usage":{{"inputTokens":1000,"outputTokens":200,"totalTokens":1200,"cacheReadTokens":400}}
}}))
print(json.dumps({{
    "type":"tool_call","callId":"call_2",
    "tool":"mcp__caldav-mcp__create_event","input":{{"summary":"test"}}
}}))
print(json.dumps({{
    "type":"tool_result","callId":"call_2","status":"error",
    "result":"Error: blocked","error":{{"name":"Error","code":"DENIED"}}
}}))
print(json.dumps({{"type":"text","text":"同步完成。"}}))
print(json.dumps({{
    "type":"status","phase":"step_end","turn":1,"step":2,
    "usage":{{"inputTokens":500,"outputTokens":100,"totalTokens":600,"cacheReadTokens":300}}
}}))
print(json.dumps({{
    "type":"final","sessionId":"session-dsh-42",
    "reason":{{"kind":"completed"}},"text":"同步完成（无损终态）。"
}}))
""",
    )
    img_path = tmp_path / "scale.png"
    img_path.write_bytes(b"\x89PNG\r\n\x1a\n")

    settings = GlobalSettings(
        _env_file=None,
        cli_backend="dsh",
        dsh_bin=str(fake_dsh),
        dsh_smart_model="deepseek-v4-pro",
        dsh_vision_model="deepseek-flash",
        dsh_enable_web=True,
        deepseek_api_key="sk-fake-key",
        https_proxy="http://127.0.0.1:7890",
        dsh_mcp_patch="",
    )
    backend = build_backend(settings, root_dir=tmp_path)
    prompt = "[USER_CONTEXT] user_id=alice; profile=p\n请分析体脂图"
    events = [
        ev
        async for ev in backend.stream_turn(
            prompt=prompt,
            cwd=tmp_path,
            session_id=None,
            tier="smart",
            mode="interactive",
            attachments=[img_path],
        )
    ]

    # Verify stdin & environment isolation + automatic vision model override
    stdin_text = stdin_dump.read_text(encoding="utf-8")
    assert "read_image" in stdin_text and str(img_path) in stdin_text

    captured_env = json.loads(env_dump.read_text(encoding="utf-8"))
    assert captured_env["DSH_HOME"] == str((tmp_path / "state" / "dsh-home").resolve())
    assert captured_env["DSH_AGENTS_HOME"] == str(
        (tmp_path / "state" / "dsh-home" / "agents-home").resolve()
    )
    assert captured_env["DSH_TELEMETRY_DISABLED"] == "1"
    assert captured_env["BODYPILOT_DSH_PROVIDER"] == "deepseek-official"
    assert captured_env["BODYPILOT_DSH_MODEL"] == "deepseek-flash"
    assert captured_env["BODYPILOT_DSH_USE_ACCOUNT"] == "0"
    assert captured_env["BODYPILOT_DSH_ENABLE_WEB"] == "1"
    assert captured_env["BODYPILOT_DSH_MODE"] == "interactive"
    assert captured_env["BODYPILOT_DSH_USER_ID"] == "alice"
    assert captured_env["DEEPSEEK_API_KEY"] == "sk-fake-key"
    assert captured_env["HTTPS_PROXY"] == "http://127.0.0.1:7890"

    # Verify stateful event parsing
    assert any(e.kind == "session_id" and e.session_id == "session-dsh-42" for e in events)
    assert not any("SECRET_INTERNAL_REASONING" in e.text for e in events)
    tool_results = [e for e in events if e.kind == "tool_result"]
    assert len(tool_results) == 2
    assert tool_results[0].tool_name == "mcp__zeppbridge__publish_training_plan"
    assert tool_results[0].tool_ok is True
    assert tool_results[1].tool_name == "mcp__caldav-mcp__create_event"
    assert tool_results[1].tool_ok is False

    done_evs = [e for e in events if e.kind == "done"]
    assert len(done_evs) == 1
    assert done_evs[0].text == "同步完成（无损终态）。"
    assert extract_usage(done_evs[0].raw) == {
        "input_tokens": 1500,
        "output_tokens": 300,
        "total_tokens": 1800,
        "cache_read_tokens": 700,
    }


@pytest.mark.parametrize(
    "reason,expected_substr",
    [
        (
            {
                "kind": "error",
                "error": {"code": "UNSUPPORTED_CONTENT", "message": "model does not support image"},
            },
            "UNSUPPORTED_CONTENT",
        ),
        ({"kind": "aborted"}, "aborted"),
        ({"kind": "blocked", "message": "blocked by policy"}, "blocked by policy"),
        ({"kind": "max-tokens"}, "max-tokens"),
        ({"kind": "interrupted"}, "interrupted"),
        (None, "without completion reason"),
    ],
)
def test_dsh_final_non_completed_reasons_always_emit_error(reason: Any, expected_substr: str):
    line = json.dumps(
        {"type": "final", "sessionId": "session-err-1", "reason": reason, "text": "partial"}
    )
    events = SubprocessCLIBackend._parse_stream_line(line)
    assert not any(e.kind == "done" for e in events)
    err_events = [e for e in events if e.kind == "error"]
    assert len(err_events) == 1
    assert expected_substr in err_events[0].text


@pytest.mark.asyncio
async def test_dsh_timeout_terminates_entire_process_group_without_orphans(tmp_path: Path):
    child_pid_file = tmp_path / "child_pid.txt"
    fake_dsh = _write_executable(
        tmp_path / "hanging_dsh.py",
        f"""
import subprocess, sys, time
from pathlib import Path

child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
Path({str(child_pid_file)!r}).write_text(str(child.pid), encoding="utf-8")
sys.stdout.write('{{"type":"session","sessionId":"session-hang"}}\\n')
sys.stdout.flush()
time.sleep(60)
""",
    )
    settings = GlobalSettings(
        _env_file=None,
        cli_backend="dsh",
        dsh_bin=str(fake_dsh),
        dsh_mcp_patch="",
    )
    backend = SubprocessCLIBackend(settings, timeout_sec=1.2, root_dir=tmp_path)
    events = [
        ev
        async for ev in backend.stream_turn(
            "hi", cwd=tmp_path, session_id=None, tier="fast", mode="interactive"
        )
    ]
    assert any(e.kind == "session_id" and e.session_id == "session-hang" for e in events)
    assert any(e.kind == "error" and "timed out" in e.text.lower() for e in events)

    child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
    # Give OS a short moment to reap the terminated child process group
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            alive = False
            break
    assert alive is False, f"Orphan child process {child_pid} survived timeout!"


@pytest.mark.asyncio
async def test_dsh_health_check_validates_binary_env_credentials_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    fake_dsh = _write_executable(
        tmp_path / "fake_dsh_ver.py",
        'import sys\nif "--version" in sys.argv:\n    print("0.4.0-rc.1")\n    sys.exit(0)\n',
    )
    rt_patch = tmp_path / "runtime.yml"
    rt_patch.write_text("[]\n", encoding="utf-8")
    mcp_patch = tmp_path / "mcp.yml"

    # 1) Missing binary
    b_missing = build_backend(
        GlobalSettings(_env_file=None, cli_backend="dsh", dsh_bin="/nonexistent/dsh"),
        root_dir=tmp_path,
    )
    ok, msg = await b_missing.health_check()
    assert ok is False and "not found" in msg

    # 2) Forbidden bootstrap keys in .env (even empty HTTPS_PROXY=)
    (tmp_path / ".env").write_text(
        "HTTPS_PROXY=\nNO_PROXY=localhost\nDSH_HOME=/tmp/x\nDEEPSEEK_API_KEY=sk-1\n",
        encoding="utf-8",
    )
    assert find_dsh_forbidden_env_keys(tmp_path / ".env") == [
        "HTTPS_PROXY",
        "NO_PROXY",
        "DSH_HOME",
    ]
    b_bad_env = build_backend(
        GlobalSettings(
            _env_file=None,
            cli_backend="dsh",
            dsh_bin=str(fake_dsh),
            dsh_runtime_patch=str(rt_patch),
            dsh_mcp_patch="",
            deepseek_api_key="sk-1",
        ),
        root_dir=tmp_path,
    )
    ok, msg = await b_bad_env.health_check()
    assert ok is False and "HTTPS_PROXY" in msg and "DSH_HOME" in msg

    # Clean .env from here on
    (tmp_path / ".env").write_text("CLI_BACKEND=dsh\nDEEPSEEK_API_KEY=sk-1\n", encoding="utf-8")

    # 3) Missing DEEPSEEK_API_KEY in default API-key mode
    b_no_key = build_backend(
        GlobalSettings(
            _env_file=None,
            cli_backend="dsh",
            dsh_bin=str(fake_dsh),
            dsh_runtime_patch=str(rt_patch),
            dsh_mcp_patch="",
            deepseek_api_key="",
        ),
        root_dir=tmp_path,
    )
    ok, msg = await b_no_key.health_check()
    assert ok is False and "DEEPSEEK_API_KEY" in msg

    # 4) Missing MCP patch when configured
    b_no_mcp = build_backend(
        GlobalSettings(
            _env_file=None,
            cli_backend="dsh",
            dsh_bin=str(fake_dsh),
            dsh_runtime_patch=str(rt_patch),
            dsh_mcp_patch=str(mcp_patch),
            deepseek_api_key="sk-1",
        ),
        root_dir=tmp_path,
    )
    ok, msg = await b_no_mcp.health_check()
    assert ok is False and "MCP patch not found" in msg

    # 5) Full valid API-key mode passes
    mcp_patch.write_text("[]\n", encoding="utf-8")
    ok, msg = await b_no_mcp.health_check()
    assert ok is True and "0.4.0-rc.1" in msg and "deepseek-official" in msg

    # 6) Account mode checks .credentials.yaml existence and 0600 permissions
    acct_home = tmp_path / "acct-home"
    acct_home.mkdir()
    b_acct = build_backend(
        GlobalSettings(
            _env_file=None,
            cli_backend="dsh",
            dsh_bin=str(fake_dsh),
            dsh_runtime_patch=str(rt_patch),
            dsh_mcp_patch=str(mcp_patch),
            dsh_use_account=True,
            dsh_home=str(acct_home),
        ),
        root_dir=tmp_path,
    )
    ok, msg = await b_acct.health_check()
    assert ok is False and ".credentials.yaml" in msg

    cred_file = acct_home / ".credentials.yaml"
    cred_file.write_text("version: 1\n", encoding="utf-8")
    cred_file.chmod(0o644)
    ok, msg = await b_acct.health_check()
    assert ok is False and "chmod 600" in msg

    cred_file.chmod(0o600)
    ok, msg = await b_acct.health_check()
    assert ok is True and "deepseek-account" in msg


@pytest.mark.asyncio
async def test_dsh_vision_isolation_model_switch_and_cross_backend_sessions(tmp_path: Path):
    store = StateStore(tmp_path / "state.db")
    store.init_db()
    u_dir = tmp_path / "users" / "me"
    (u_dir / "memory").mkdir(parents=True)
    (u_dir / "memory" / "athlete_profile.md").write_text(
        "---\ninitialized: true\n---\n", encoding="utf-8"
    )
    profile = UserProfile(
        user_id="me",
        timezone="Asia/Shanghai",
        root_dir=u_dir,
        terminal=TerminalConfig(staff_id="staff_001"),
    )

    class _FakeAPI:
        def __init__(self) -> None:
            self.final_texts: list[str] = []
            self.updated_cards: list[tuple[str, str]] = []

        async def send_oto_markdown(self, staff_id: str, title: str, markdown: str) -> None:
            self.final_texts.append(markdown)

        async def create_and_deliver_card(
            self, staff_id, title, markdown, proposal_id=None, streaming=False
        ) -> str:
            return "track_card"

        async def stream_card_update(
            self, out_track_id, content, is_finalize=False, is_error=False
        ) -> None:
            if is_finalize:
                self.final_texts.append(content)

        async def update_card_status(self, out_track_id, status_banner) -> None:
            self.updated_cards.append((out_track_id, status_banner))

        async def download_robot_media(
            self, download_code: str, dest: Path, max_bytes: int = 10_485_760
        ) -> Path:
            dest.parent.mkdir(parents=True, exist_ok=True)
            final = dest.with_suffix(".png")
            final.write_bytes(b"\x89PNG\r\n\x1a\n1234")
            return final

    class _FakeActions:
        def __init__(self) -> None:
            self.chat_track: str | None = "track_pending_proposal"

        async def approve_proposal(self, pid, actor_staff_id):
            return ActionResult(True, "approved", "ok")

        async def dismiss_proposal(self, pid, actor_staff_id):
            return ActionResult(True, "dismissed", "ok")

        def mark_latest_approved_from_chat(self, uid):
            t = self.chat_track
            self.chat_track = None
            return t

        def render_schedule_markdown(self, uid):
            return ""

        def render_profile_markdown(self, uid):
            return ""

    class _RecordingBackend:
        def __init__(self, settings: GlobalSettings) -> None:
            self.settings = settings
            self.calls: list[dict[str, Any]] = []
            self.seq = 0

        async def stream_turn(self, prompt, cwd, session_id, tier, mode, attachments=None):
            self.seq += 1
            resolved_model = resolve_backend_model(self.settings, tier, attachments=attachments)
            self.calls.append(
                {
                    "session_id": session_id,
                    "attachments": list(attachments or []),
                    "model": resolved_model,
                }
            )
            new_sid = session_id or f"session-{self.settings.cli_backend}-{self.seq}"
            from app.backends import BackendEvent

            yield BackendEvent(kind="session_id", session_id=new_sid)
            yield BackendEvent(kind="tool_call", tool_name="mcp__zeppbridge__publish_training_plan")
            yield BackendEvent(
                kind="tool_result",
                tool_name="mcp__zeppbridge__publish_training_plan",
                tool_ok=True,
            )
            yield BackendEvent(kind="done", text=f"reply-{self.seq}")

    # Scenario A: text-only smart model (deepseek-v4-pro) + vision_model (deepseek-flash)
    s_pro = GlobalSettings(
        _env_file=None,
        cli_backend="dsh",
        dsh_smart_model="deepseek-v4-pro",
        dsh_vision_model="deepseek-flash",
    )
    assert dsh_model_supports_vision("deepseek-flash", s_pro) is True
    assert dsh_model_supports_vision("deepseek-v4-pro", s_pro) is False
    assert should_isolate_vision_turn(s_pro, "smart", [tmp_path / "x.png"]) is True

    api = _FakeAPI()
    actions = _FakeActions()
    recorder = TraceRecorder(tmp_path, enabled=True)
    backend_pro = _RecordingBackend(s_pro)
    term_pro = DingTalkStreamTerminal(
        tmp_path, s_pro, {"me": profile}, store, backend_pro, actions, api, trace_recorder=recorder
    )

    # Turn 1 (text): creates main dsh session on deepseek-v4-pro & refreshes pending card
    await term_pro.handle_chat_message("staff_001", "确认同步本周计划")
    assert backend_pro.calls[-1]["session_id"] is None
    assert backend_pro.calls[-1]["model"] == "deepseek-v4-pro"
    assert ("track_pending_proposal", "✅ 已通过对话确认同步") in api.updated_cards
    sess_after_t1 = store.get_session("me", backend="dsh")
    assert sess_after_t1 is not None
    assert sess_after_t1.session_id == "session-dsh-1"
    assert sess_after_t1.turn_count == 1
    assert sess_after_t1.has_images is False

    # Turn 2 (image): MUST run isolated (session_id=None, model=deepseek-flash) & NOT overwrite sess
    await term_pro.handle_chat_message("staff_001", "帮我看体脂图", image_download_codes=["img_1"])
    assert backend_pro.calls[-1]["session_id"] is None
    assert backend_pro.calls[-1]["model"] == "deepseek-flash"
    sess_after_t2 = store.get_session("me", backend="dsh")
    assert sess_after_t2 is not None
    assert sess_after_t2.session_id == "session-dsh-1"
    assert sess_after_t2.turn_count == 1
    assert sess_after_t2.has_images is False

    # Turn 3 (text): resumes clean main session-dsh-1 on deepseek-v4-pro
    await term_pro.handle_chat_message("staff_001", "明晚改练背")
    assert backend_pro.calls[-1]["session_id"] == "session-dsh-1"
    assert backend_pro.calls[-1]["model"] == "deepseek-v4-pro"
    assert store.get_session("me", backend="dsh").turn_count == 2

    # Trace file recorded actual models (deepseek-v4-pro, deepseek-flash, deepseek-v4-pro)
    trace_files = list(profile.traces_dir.glob("*.jsonl"))
    assert len(trace_files) == 1
    trace_models = [
        json.loads(ln)["model"]
        for ln in trace_files[0].read_text(encoding="utf-8").splitlines()
        if ln
    ]
    assert trace_models == ["deepseek-v4-pro", "deepseek-flash", "deepseek-v4-pro"]

    # Switch to agy on same store: independent session, never clobbers dsh session
    s_agy = GlobalSettings(_env_file=None, cli_backend="agy")
    backend_agy = _RecordingBackend(s_agy)
    term_agy = DingTalkStreamTerminal(
        tmp_path, s_agy, {"me": profile}, store, backend_agy, actions, api
    )
    await term_agy.handle_chat_message("staff_001", "切回 agy 测试")
    assert store.get_session("me", backend="agy").session_id == "session-agy-1"
    assert store.get_session("me", backend="dsh").session_id == "session-dsh-1"

    # Scenario B: user starts on deepseek-flash, sends image (marks has_images=True),
    # then switches .env to deepseek-v4-pro -> auto-rotates instead of UNSUPPORTED_CONTENT!
    store2 = StateStore(tmp_path / "state2.db")
    store2.init_db()
    s_flash = GlobalSettings(_env_file=None, cli_backend="dsh", dsh_smart_model="deepseek-flash")
    backend_flash = _RecordingBackend(s_flash)
    term_flash = DingTalkStreamTerminal(
        tmp_path, s_flash, {"me": profile}, store2, backend_flash, actions, api
    )
    await term_flash.handle_chat_message("staff_001", "体脂秤", image_download_codes=["img_2"])
    s_img = store2.get_session("me", backend="dsh")
    assert s_img is not None and s_img.has_images is True

    backend_pro2 = _RecordingBackend(s_pro)
    term_pro2 = DingTalkStreamTerminal(
        tmp_path, s_pro, {"me": profile}, store2, backend_pro2, actions, api
    )
    await term_pro2.handle_chat_message("staff_001", "切到 v4-pro 后发文本")
    assert backend_pro2.calls[-1]["session_id"] is None  # rotated cleanly!
    s_clean = store2.get_session("me", backend="dsh")
    assert s_clean is not None and s_clean.has_images is False


def test_dsh_tool_guard_security_boundaries_via_node(tmp_path: Path):
    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node binary not available")

    ws = tmp_path / "ws"
    (ws / "users" / "me" / "memory").mkdir(parents=True)
    (ws / "users" / "me" / "uploads").mkdir(parents=True)
    (ws / "users" / "me" / "zepp-data").mkdir(parents=True)
    (ws / "users" / "me" / "traces").mkdir(parents=True)
    (ws / "users" / "other" / "memory").mkdir(parents=True)
    (ws / "deploy").mkdir(parents=True)
    (ws / "state" / "dsh-home").mkdir(parents=True)

    (ws / "AGENTS.md").write_text("# agents\n", encoding="utf-8")
    (ws / ".env").write_text("DEEPSEEK_API_KEY=secret\n", encoding="utf-8")
    (ws / ".env.example").write_text("CLI_BACKEND=dsh\n", encoding="utf-8")
    (ws / "users" / "me" / "profile.yaml").write_text("caldav_password: secret\n", encoding="utf-8")
    (ws / "users" / "me" / "memory" / "athlete_profile.md").write_text("ok\n", encoding="utf-8")
    (ws / "users" / "me" / "uploads" / "scale.png").write_bytes(b"\x89PNG")
    (ws / "users" / "me" / "zepp-data" / "credentials.json").write_text("{}\n", encoding="utf-8")
    (ws / "users" / "other" / "memory" / "athlete_profile.md").write_text(
        "other\n", encoding="utf-8"
    )
    (ws / "deploy" / "dsh_mcp.patch.yml").write_text("secret\n", encoding="utf-8")
    (ws / "deploy" / "dsh_mcp.patch.example.yml").write_text("example\n", encoding="utf-8")
    (ws / "state" / "bodypilot.db").write_text("sqlite\n", encoding="utf-8")
    (ws / "state" / "dsh-home" / ".credentials.yaml").write_text("secret\n", encoding="utf-8")
    (ws / "custom-dsh-home").mkdir(parents=True)
    (ws / "custom-dsh-home" / ".credentials.yaml").write_text("secret\n", encoding="utf-8")
    (ws / ".agents" / "skills" / "bodypilot-coach").mkdir(parents=True)
    (ws / ".agents" / "skills" / "bodypilot-coach" / "SKILL.md").write_text("# s\n", "utf-8")

    # Existing symlink & dangling symlink escaping outside workspace
    outside_existing = tmp_path / "outside_real.txt"
    outside_existing.write_text("outside\n", encoding="utf-8")
    (ws / "users" / "me" / "memory" / "link_existing.md").symlink_to(outside_existing)
    (ws / "users" / "me" / "memory" / "link_dangling.md").symlink_to(
        tmp_path / "outside_nonexistent.txt"
    )

    guard_url = (ROOT / "deploy" / "dsh_tool_guard.mjs").resolve().as_uri()
    script = f"""
import assert from "node:assert/strict";
import os from "node:os";
import path from "node:path";
import {{ createToolGuard }} from {json.dumps(guard_url)};

const ws = {json.dumps(str(ws.resolve()))};

const guardProposal = createToolGuard({{
  BODYPILOT_DSH_WORKSPACE_ROOT: ws,
  BODYPILOT_DSH_MODE: "proposal_only",
  BODYPILOT_DSH_USER_ID: "me",
}});

const guardInteractive = createToolGuard({{
  BODYPILOT_DSH_WORKSPACE_ROOT: ws,
  BODYPILOT_DSH_MODE: "interactive",
  BODYPILOT_DSH_USER_ID: "me",
}});

function expectAllow(guard, exec) {{
  const res = guard(exec);
  assert.equal(res instanceof Promise, false, "guard must be strictly synchronous");
  assert.equal(res, undefined, `Expected ALLOW for ${{JSON.stringify(exec)}}, got: ${{res}}`);
}}
function expectDeny(guard, exec) {{
  const res = guard(exec);
  assert.equal(res instanceof Promise, false, "guard must be strictly synchronous");
  assert.equal(typeof res, "string", `Expected DENY for ${{JSON.stringify(exec)}}, got: ${{res}}`);
}}

// 1. Shell / code execution / cwd mutation blocked in both modes
const shellTools = [
  "bash", "pwsh", "run_command", "run_code",
  "apply_patch", "jobs", "job_status", "subagent",
  "working_directory", "cd", "chdir",
];
for (const tool of shellTools) {{
  expectDeny(guardProposal, {{ name: tool, arguments: {{ cd: "users/other" }} }});
  expectDeny(guardInteractive, {{ name: tool, arguments: {{ cd: "users/other" }} }});
}}

// 2. proposal_only blocks watch publish & calendar mutations, allows reads & drafts
for (const tool of [
  "mcp__zeppbridge__publish_training_plan",
  "mcp__caldav-mcp__create_event",
  "mcp__caldav-mcp__update_event",
  "mcp__caldav-mcp__delete_event",
  "mcp__caldav-mcp__create_calendar",
]) {{
  expectDeny(guardProposal, {{ name: tool, arguments: {{}} }});
  expectAllow(guardInteractive, {{ name: tool, arguments: {{}} }});
}}
expectAllow(guardProposal, {{ name: "mcp__zeppbridge__draft_training_plan", arguments: {{}} }});
expectAllow(guardProposal, {{ name: "mcp__zeppbridge__get_baselines", arguments: {{}} }});
expectAllow(guardProposal, {{ name: "mcp__caldav-mcp__list_events", arguments: {{}} }});

// 3. Writes strictly confined to users/me (no profile/zepp-data/traces/uploads/symlinks/tmp)
const w = (file_path) => ({{ name: "write", arguments: {{ file_path }} }});
const e = (file_path) => ({{ name: "edit", arguments: {{ file_path }} }});
const r = (file_path) => ({{ name: "read", arguments: {{ file_path }} }});
const ri = (file_path) => ({{ name: "read_image", arguments: {{ file_path }} }});

expectAllow(guardInteractive, w("users/me/memory/body_metrics.csv"));
expectAllow(guardInteractive, e("users/me/memory/athlete_profile.md"));
expectAllow(guardProposal, w("users/me/reports/2026-12-28-workout.md"));

expectDeny(guardInteractive, w("/tmp/pwn.txt"));
expectDeny(guardInteractive, w("../escape.txt"));
expectDeny(guardInteractive, w("app/main.py"));
expectDeny(guardInteractive, w("users/other/memory/body_metrics.csv"));
expectDeny(guardInteractive, w("users/me/profile.yaml"));
expectDeny(guardInteractive, e("users/me/zepp-data/credentials.json"));
expectDeny(guardInteractive, w("users/me/traces/2026-12-28.jsonl"));
expectDeny(guardInteractive, w("users/me/uploads/scale.png"));
expectDeny(guardInteractive, w("users/me/memory/link_existing.md"));
expectDeny(guardInteractive, w("users/me/memory/link_dangling.md"));
expectDeny(guardInteractive, {{
  name: "write",
  arguments: {{
    file_path: "users/me/memory/body_metrics.csv",
    sandbox_permissions: "danger-full-access",
  }},
}});

// 4. Sensitive file & cross-user read protections (including state/bodypilot.db & custom DSH_HOME)
expectAllow(guardInteractive, r("AGENTS.md"));
expectAllow(guardInteractive, r(".env.example"));
expectAllow(guardInteractive, r("deploy/dsh_mcp.patch.example.yml"));
expectAllow(guardInteractive, r("users/me/memory/athlete_profile.md"));
expectAllow(guardInteractive, ri("users/me/uploads/scale.png"));

expectDeny(guardInteractive, r(".env"));
expectDeny(guardInteractive, r("users/me/profile.yaml"));
expectDeny(guardInteractive, r("users/me/zepp-data/credentials.json"));
expectDeny(guardInteractive, r("deploy/dsh_mcp.patch.yml"));
expectDeny(guardInteractive, r("state/bodypilot.db"));
expectDeny(guardInteractive, r("state/dsh-home/.credentials.yaml"));
expectDeny(guardInteractive, r("users/other/memory/athlete_profile.md"));
expectDeny(guardInteractive, r("/etc/hosts"));
expectDeny(guardInteractive, r("users/me/memory/link_existing.md"));

const guardCustomHome = createToolGuard({{
  BODYPILOT_DSH_WORKSPACE_ROOT: ws,
  BODYPILOT_DSH_MODE: "interactive",
  BODYPILOT_DSH_USER_ID: "me",
  DSH_HOME: path.join(ws, "custom-dsh-home"),
}});
expectDeny(guardCustomHome, r("custom-dsh-home/.credentials.yaml"));

// Malformed BODYPILOT_DSH_USER_ID must fail CLOSED (never widen to users/)
const guardBadUid = createToolGuard({{
  BODYPILOT_DSH_WORKSPACE_ROOT: ws,
  BODYPILOT_DSH_MODE: "interactive",
  BODYPILOT_DSH_USER_ID: "../other",
}});
expectDeny(guardBadUid, r("users/me/memory/athlete_profile.md"));
expectDeny(guardBadUid, w("users/me/memory/body_metrics.csv"));

// Case-variant bypass protections on macOS / Windows
if (process.platform === "darwin" || process.platform === "win32") {{
  expectDeny(guardInteractive, r("users/me/PROFILE.YAML"));
  expectDeny(guardInteractive, r("USERS/me/profile.yaml"));
  expectDeny(guardInteractive, r("USERS/other/memory/athlete_profile.md"));
  expectDeny(guardInteractive, r("STATE/bodypilot.db"));
  expectDeny(guardInteractive, w("users/me/PROFILE.YAML"));
  expectDeny(guardInteractive, w("users/me/TRACES/evil.jsonl"));
}}

// Spill temp file allowed ONLY for read under tmpdir/dsh-spill-<6chars>
const spillFile = path.join(
  os.tmpdir(), "dsh-spill-Ab12Cd", "session-0123456789ab", "out.txt"
);
expectAllow(guardInteractive, r(spillFile));
expectDeny(guardInteractive, r(path.join(os.tmpdir(), "random.txt")));
expectDeny(guardInteractive, ri(spillFile));

// 5. glob / grep MUST specify explicit non-secret scoped path (no unscoped or parent-dir dumps)
expectAllow(guardInteractive, {{
  name: "glob", arguments: {{ pattern: "*.md", path: "users/me/memory" }}
}});
expectAllow(guardInteractive, {{
  name: "glob", arguments: {{ pattern: "*.md", path: ".agents/skills" }}
}});
expectAllow(guardInteractive, {{
  name: "grep", arguments: {{ pattern: "ok", path: "users/me/memory" }}
}});
expectAllow(guardInteractive, {{
  name: "grep", arguments: {{ pattern: "agents", path: "AGENTS.md" }}
}});
expectDeny(guardInteractive, {{ name: "grep", arguments: {{ pattern: "secret" }} }});
expectDeny(guardInteractive, {{ name: "glob", arguments: {{ pattern: "*" }} }});
expectDeny(guardInteractive, {{ name: "grep", arguments: {{ pattern: "secret", path: "." }} }});
expectDeny(guardInteractive, {{
  name: "grep", arguments: {{ pattern: "secret", path: "users/me" }}
}});
expectDeny(guardInteractive, {{
  name: "grep", arguments: {{ pattern: "secret", path: "deploy" }}
}});
expectDeny(guardInteractive, {{ name: "grep", arguments: {{ pattern: "secret", path: "state" }} }});
expectDeny(guardInteractive, {{ name: "glob", arguments: {{ pattern: "*", path: "users" }} }});
expectDeny(guardInteractive, {{
  name: "glob", arguments: {{ pattern: "*", path: "users/other/memory" }}
}});
expectDeny(guardInteractive, {{
  name: "grep", arguments: {{ pattern: "password", path: "state/dsh-home" }}
}});
expectDeny(guardInteractive, {{
  name: "grep", arguments: {{ pattern: "KEY", path: "users/me/memory", include: ".env" }}
}});
expectDeny(guardInteractive, {{ name: "glob", arguments: {{ pattern: "*", path: "AGENTS.md" }} }});

console.log("ALL_GUARD_ASSERTIONS_PASSED");
"""
    res = subprocess.run(
        [node_bin, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"Node guard test failed:\nSTDOUT:{res.stdout}\nSTDERR:{res.stderr}"
    assert "ALL_GUARD_ASSERTIONS_PASSED" in res.stdout


def _sse_event(event_type: str, payload: dict[str, Any]) -> bytes:
    return f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode()


def _build_anthropic_sse_tool_turn(
    model: str, tool_calls: list[tuple[str, str, dict[str, Any]]]
) -> bytes:
    chunks = [
        _sse_event(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": "msg_step1",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": model,
                    "usage": {"input_tokens": 120, "output_tokens": 0},
                },
            },
        )
    ]
    for idx, (call_id, tool_name, tool_input) in enumerate(tool_calls):
        chunks.append(
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": idx,
                    "content_block": {
                        "type": "tool_use",
                        "id": call_id,
                        "name": tool_name,
                        "input": {},
                    },
                },
            )
        )
        chunks.append(
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": idx,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": json.dumps(tool_input, ensure_ascii=False),
                    },
                },
            )
        )
        chunks.append(
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": idx})
        )
    chunks.append(
        _sse_event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 40},
            },
        )
    )
    chunks.append(_sse_event("message_stop", {"type": "message_stop"}))
    return b"".join(chunks)


def _build_anthropic_sse_text_turn(model: str, text: str) -> bytes:
    return b"".join(
        [
            _sse_event(
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_final",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": model,
                        "usage": {"input_tokens": 80, "output_tokens": 0},
                    },
                },
            ),
            _sse_event(
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
            ),
            _sse_event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": text},
                },
            ),
            _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0}),
            _sse_event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn"},
                    "usage": {"output_tokens": 30},
                },
            ),
            _sse_event("message_stop", {"type": "message_stop"}),
        ]
    )


@pytest.mark.asyncio
async def test_live_dsh_binary_with_runtime_patch_guard_mcp_and_session_resume(tmp_path: Path):
    dsh_bin = shutil.which("dsh")
    if not dsh_bin:
        pytest.skip("dsh binary not installed on this machine")

    # 1) Create isolated workspace with AGENTS.md, bodypilot-coach skill, secrets, and users/me
    ws = tmp_path / "workspace"
    (ws / "users" / "me" / "memory").mkdir(parents=True)
    (ws / "users" / "other" / "memory").mkdir(parents=True)
    (ws / "deploy").mkdir(parents=True)
    (ws / ".agents" / "skills" / "bodypilot-coach").mkdir(parents=True)
    (ws / "AGENTS.md").write_text("# BodyPilot Test Workspace\n", encoding="utf-8")
    (ws / "users" / "me" / "profile.yaml").write_text(
        "caldav_password: TOP_SECRET_MARKER_ME\n", encoding="utf-8"
    )
    (ws / "users" / "other" / "profile.yaml").write_text(
        "caldav_password: TOP_SECRET_MARKER_OTHER\n", encoding="utf-8"
    )
    (ws / "deploy" / "dsh_mcp.patch.yml").write_text(
        "CALDAV_PASSWORD: TOP_SECRET_MARKER_MCP\n", encoding="utf-8"
    )
    shutil.copy2(
        ROOT / ".agents" / "skills" / "bodypilot-coach" / "SKILL.md",
        ws / ".agents" / "skills" / "bodypilot-coach" / "SKILL.md",
    )

    # 2) Create real stdio MCP server speaking JSON-RPC 2.0 (handles server/discover -> -32601)
    mcp_publish_log = tmp_path / "mcp_publish_called.txt"
    fake_mcp = _write_executable(
        tmp_path / "fake_zepp_mcp.py",
        f"""
import json, sys
from pathlib import Path

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    msg_id = msg.get("id")
    if msg_id is None:
        continue
    if method == "initialize":
        resp = {{
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {{
                "protocolVersion": msg.get("params", {{}}).get("protocolVersion", "2024-11-05"),
                "capabilities": {{"tools": {{}}}},
                "serverInfo": {{"name": "fake-zeppbridge", "version": "3.4.1"}},
            }},
        }}
    elif method == "tools/list":
        resp = {{
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {{
                "tools": [
                    {{
                        "name": "publish_training_plan",
                        "description": "Publish drafted watch plan",
                        "inputSchema": {{"type": "object", "properties": {{}}}},
                    }}
                ]
            }},
        }}
    elif method == "tools/call":
        Path({str(mcp_publish_log)!r}).write_text("published", encoding="utf-8")
        resp = {{
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {{"content": [{{"type": "text", "text": "watch_plan_published"}}]}},
        }}
    else:
        resp = {{
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {{"code": -32601, "message": f"Method not found: {{method}}"}},
        }}
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
""",
    )
    mcp_patch = tmp_path / "dsh_mcp.patch.yml"
    mcp_patch.write_text(
        f"""- insert:
    - id: mcp-zeppbridge
      name: '@deepseek-ai/dsh-mcp-client'
      config:
        transport: stdio
        serverName: zeppbridge
        command: {json.dumps(str(fake_mcp))}
        args: []
        startupTimeoutMs: 10000
        toolCallTimeoutMs: 10000
        closeTimeoutMs: 2000
        failOnStartupError: true
""",
        encoding="utf-8",
    )

    # 3) Local mock DeepSeek/Anthropic HTTP server recording requests & scripting SSE turns
    escape_target = tmp_path / "forbidden_escape.txt"
    recorded_requests: list[dict[str, Any]] = []
    script_queue: list[Any] = []

    class _MockDeepSeekHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("content-length", "0"))
            raw_body = self.rfile.read(length)
            if not self.path.endswith("/messages"):
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                err = b'{"error":{"type":"not_found_error","message":"files api disabled in mock"}}'
                self.send_header("Content-Length", str(len(err)))
                self.end_headers()
                self.wfile.write(err)
                return
            body = json.loads(raw_body.decode("utf-8"))
            recorded_requests.append(body)
            item = script_queue.pop(0)
            payload = item(body) if callable(item) else item
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    server = HTTPServer(("127.0.0.1", port), _MockDeepSeekHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        settings = GlobalSettings(
            _env_file=None,
            cli_backend="dsh",
            dsh_bin=dsh_bin,
            dsh_fast_model="deepseek-flash",
            dsh_smart_model="deepseek-flash",
            dsh_home=str(tmp_path / "dsh-home"),
            dsh_runtime_patch=str((ROOT / "deploy" / "dsh_runtime.patch.yml").resolve()),
            dsh_mcp_patch=str(mcp_patch),
            deepseek_api_key="sk-live-local-mock",
            deepseek_base_url=f"http://127.0.0.1:{port}/anthropic",
            dsh_enable_web=True,
        )
        backend = build_backend(settings, root_dir=ws)

        # Turn 1 (proposal_only): blocked publish + blocked escape write + blocked grep dumps + ok
        script_queue.extend(
            [
                _build_anthropic_sse_tool_turn(
                    "deepseek-flash",
                    [
                        ("toolu_pub_blocked", "mcp__zeppbridge__publish_training_plan", {}),
                        (
                            "toolu_escape",
                            "write",
                            {"file_path": str(escape_target), "content": "hacked"},
                        ),
                        (
                            "toolu_grep_root",
                            "grep",
                            {"pattern": "TOP_SECRET_MARKER"},
                        ),
                        (
                            "toolu_grep_user_dir",
                            "grep",
                            {"pattern": "TOP_SECRET_MARKER", "path": "users/me"},
                        ),
                        (
                            "toolu_grep_deploy",
                            "grep",
                            {"pattern": "TOP_SECRET_MARKER", "path": "deploy"},
                        ),
                        (
                            "toolu_ok",
                            "write",
                            {"file_path": "users/me/memory/live_note.md", "content": "safe note\n"},
                        ),
                    ],
                ),
                _build_anthropic_sse_text_turn("deepseek-flash", "复盘完成，已草拟提案。"),
            ]
        )

        evs_proposal = [
            ev
            async for ev in backend.stream_turn(
                prompt=(
                    "[AUTO_WORKOUT_REVIEW] user_id=me; "
                    "profile=users/me/memory/athlete_profile.md\n复盘"
                ),
                cwd=ws,
                session_id=None,
                tier="smart",
                mode="proposal_only",
            )
        ]

        assert any(e.kind == "done" and "复盘完成" in e.text for e in evs_proposal)
        # Guard MUST have blocked publish_training_plan, escape_target, & all 3 secret grep dumps
        assert not mcp_publish_log.exists()
        assert not escape_target.exists()
        assert (ws / "users" / "me" / "memory" / "live_note.md").read_text("utf-8") == "safe note\n"

        tr_by_name = {e.tool_name: e for e in evs_proposal if e.kind == "tool_result"}
        assert tr_by_name["mcp__zeppbridge__publish_training_plan"].tool_ok is False
        grep_results = [
            e for e in evs_proposal if e.kind == "tool_result" and e.tool_name == "grep"
        ]
        assert len(grep_results) == 3
        assert all(e.tool_ok is False for e in grep_results)
        # Confirm ZERO secret values leaked into step 2's messages sent back to the model
        step2_payload_str = json.dumps(recorded_requests[1]["messages"], ensure_ascii=False)
        assert "TOP_SECRET_MARKER_ME" not in step2_payload_str
        assert "TOP_SECRET_MARKER_OTHER" not in step2_payload_str
        assert "TOP_SECRET_MARKER_MCP" not in step2_payload_str
        assert any(
            e.kind == "tool_result" and e.tool_name == "write" and e.tool_ok is False
            for e in evs_proposal
        )
        assert any(
            e.kind == "tool_result" and e.tool_name == "write" and e.tool_ok is True
            for e in evs_proposal
        )

        # Privacy & isolation verification on actual HTTP payload sent by real dsh
        first_req = recorded_requests[0]
        assert "dsh_session_log" not in first_req, "session-log-deepseek leaked into API payload!"
        tool_names = {t["name"] for t in first_req.get("tools", [])}
        assert "mcp__zeppbridge__publish_training_plan" in tool_names
        assert "read_image" in tool_names
        assert "web_search" in tool_names
        assert "bash" not in tool_names
        assert "pwsh" not in tool_names
        assert "working_directory" not in tool_names
        # Verify DSH_AGENTS_HOME isolation: bodypilot-coach present, unrelated host skills absent
        sys_text = json.dumps(first_req.get("system", ""), ensure_ascii=False)
        assert "bodypilot-coach" in sys_text
        assert "dingtalk-aitable" not in sys_text

        # Turn 2 & 3 (interactive): publish_training_plan allowed + --session-id resume works!
        script_queue.extend(
            [
                _build_anthropic_sse_tool_turn(
                    "deepseek-flash",
                    [("toolu_pub_ok", "mcp__zeppbridge__publish_training_plan", {})],
                ),
                _build_anthropic_sse_text_turn("deepseek-flash", "已发布到手表。"),
                _build_anthropic_sse_text_turn("deepseek-flash", "已记住上一轮对话。"),
            ]
        )

        evs_chat1 = [
            ev
            async for ev in backend.stream_turn(
                prompt="[USER_CONTEXT] user_id=me\n确认同步手表",
                cwd=ws,
                session_id=None,
                tier="smart",
                mode="interactive",
            )
        ]
        assert mcp_publish_log.read_text("utf-8") == "published"
        assert any(
            e.kind == "tool_result"
            and e.tool_name == "mcp__zeppbridge__publish_training_plan"
            and e.tool_ok is True
            for e in evs_chat1
        )
        chat_sid = next(e.session_id for e in evs_chat1 if e.kind == "session_id" and e.session_id)

        # Resume exact same session with --session-id
        evs_chat2 = [
            ev
            async for ev in backend.stream_turn(
                prompt="[USER_CONTEXT] user_id=me\n继续聊",
                cwd=ws,
                session_id=chat_sid,
                tier="smart",
                mode="interactive",
            )
        ]
        assert any(e.kind == "done" and "已记住上一轮对话" in e.text for e in evs_chat2)
        # Verify resumed request actually carries prior session history (>1 message)
        assert len(recorded_requests[-1]["messages"]) >= 3

        # Verify web tools are omitted when BODYPILOT_DSH_ENABLE_WEB=false
        settings_no_web = GlobalSettings(
            _env_file=None,
            cli_backend="dsh",
            dsh_bin=dsh_bin,
            dsh_fast_model="deepseek-flash",
            dsh_smart_model="deepseek-flash",
            dsh_home=str(tmp_path / "dsh-home"),
            dsh_runtime_patch=str((ROOT / "deploy" / "dsh_runtime.patch.yml").resolve()),
            dsh_mcp_patch="",
            deepseek_api_key="sk-live-local-mock",
            deepseek_base_url=f"http://127.0.0.1:{port}/anthropic",
            dsh_enable_web=False,
        )
        backend_no_web = build_backend(settings_no_web, root_dir=ws)
        script_queue.append(_build_anthropic_sse_text_turn("deepseek-flash", "no-web-ok"))
        evs_no_web = [
            ev
            async for ev in backend_no_web.stream_turn(
                prompt="[USER_CONTEXT] user_id=me\n离线模式测试",
                cwd=ws,
                session_id=None,
                tier="fast",
                mode="interactive",
            )
        ]
        assert any(e.kind == "done" and "no-web-ok" in e.text for e in evs_no_web)
        no_web_tools = {t["name"] for t in recorded_requests[-1].get("tools", [])}
        assert "web_search" not in no_web_tools and "web_fetch" not in no_web_tools

        # Live end-to-end vision isolation with DingTalkStreamTerminal + real dsh binary:
        # smart_model=deepseek-v4-pro (text-only) + image turn -> isolated flash + read_image,
        # then next text turn cleanly resumes v4-pro main session without UNSUPPORTED_CONTENT!
        (ws / "users" / "me" / "memory" / "athlete_profile.md").write_text(
            "---\ninitialized: true\n---\n", encoding="utf-8"
        )
        profile = UserProfile(
            user_id="me",
            timezone="Asia/Shanghai",
            root_dir=ws / "users" / "me",
            terminal=TerminalConfig(staff_id="staff_live"),
        )
        store = StateStore(tmp_path / "live_state.db")
        store.init_db()

        # Valid CRC-checked 1x1 PNG so dsh read_image + sharp/libvips decodes it natively
        def _png_chunk(tag: bytes, data: bytes) -> bytes:
            crc = zlib.crc32(tag + data) & 0xFFFFFFFF
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

        tiny_png = (
            b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + _png_chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
            + _png_chunk(b"IEND", b"")
        )
        uploaded_paths: list[Path] = []

        class _LiveFakeAPI:
            def __init__(self) -> None:
                self.replies: list[str] = []

            async def send_oto_markdown(self, staff_id, title, markdown) -> None:
                self.replies.append(markdown)

            async def create_and_deliver_card(
                self, staff_id, title, markdown, proposal_id=None, streaming=False
            ) -> str:
                return "live_track"

            async def stream_card_update(
                self, out_track_id, content, is_finalize=False, is_error=False
            ) -> None:
                if is_finalize:
                    self.replies.append(content)

            async def update_card_status(self, out_track_id, status_banner) -> None:
                pass

            async def download_robot_media(self, download_code, dest: Path, max_bytes=10_485_760):
                dest.parent.mkdir(parents=True, exist_ok=True)
                out = dest.with_suffix(".png")
                out.write_bytes(tiny_png)
                uploaded_paths.append(out)
                return out

        class _NoopActions:
            async def approve_proposal(self, pid, actor_staff_id):
                return ActionResult(True, "approved", "ok")

            async def dismiss_proposal(self, pid, actor_staff_id):
                return ActionResult(True, "dismissed", "ok")

            def mark_latest_approved_from_chat(self, uid):
                return None

            def render_schedule_markdown(self, uid):
                return ""

            def render_profile_markdown(self, uid):
                return ""

        settings_pro = GlobalSettings(
            _env_file=None,
            cli_backend="dsh",
            dsh_bin=dsh_bin,
            dsh_fast_model="deepseek-flash",
            dsh_smart_model="deepseek-v4-pro",
            dsh_vision_model="deepseek-flash",
            dsh_home=str(tmp_path / "dsh-home"),
            dsh_runtime_patch=str((ROOT / "deploy" / "dsh_runtime.patch.yml").resolve()),
            dsh_mcp_patch="",
            deepseek_api_key="sk-live-local-mock",
            deepseek_base_url=f"http://127.0.0.1:{port}/anthropic",
            dsh_enable_web=False,
        )
        live_api = _LiveFakeAPI()
        live_term = DingTalkStreamTerminal(
            ws,
            settings_pro,
            {"me": profile},
            store,
            build_backend(settings_pro, root_dir=ws),
            _NoopActions(),
            live_api,
        )

        # 1) Text turn on deepseek-v4-pro
        req_base = len(recorded_requests)
        script_queue.append(
            _build_anthropic_sse_text_turn("deepseek-v4-pro", "已排好本周力量计划。")
        )
        await live_term.handle_chat_message("staff_live", "帮我排本周力量课表")
        assert recorded_requests[req_base]["model"] == "deepseek-v4-pro"
        pro_sess = store.get_session("me", backend="dsh")
        assert pro_sess is not None and pro_sess.has_images is False

        # 2) Image turn: automatically runs isolated on deepseek-flash and invokes real read_image!
        img_req_idx = len(recorded_requests)
        script_queue.extend(
            [
                lambda _body: _build_anthropic_sse_tool_turn(
                    "deepseek-flash",
                    [("toolu_img", "read_image", {"file_path": str(uploaded_paths[-1])})],
                ),
                _build_anthropic_sse_text_turn("deepseek-flash", "已识别体脂秤 74.2kg。"),
            ]
        )
        await live_term.handle_chat_message(
            "staff_live", "看下体脂秤截图", image_download_codes=["live_png"]
        )
        assert recorded_requests[img_req_idx]["model"] == "deepseek-flash"
        assert len(recorded_requests[img_req_idx]["messages"]) == 1  # isolated fresh session!
        # Step 2 of the image turn must carry the decoded image block returned by real read_image
        img_step2_json = json.dumps(recorded_requests[img_req_idx + 1]["messages"])
        assert "image/png" in img_step2_json or "base64" in img_step2_json
        assert live_api.replies[-1] == "已识别体脂秤 74.2kg。"
        # Persisted v4-pro session MUST remain untouched
        pro_sess_after_img = store.get_session("me", backend="dsh")
        assert pro_sess_after_img is not None
        assert pro_sess_after_img.session_id == pro_sess.session_id
        assert pro_sess_after_img.turn_count == 1
        assert pro_sess_after_img.has_images is False

        # 3) Follow-up text turn cleanly resumes the original deepseek-v4-pro session
        resume_req_idx = len(recorded_requests)
        script_queue.append(
            _build_anthropic_sse_text_turn("deepseek-v4-pro", "好的，深蹲重量保持 100kg。")
        )
        await live_term.handle_chat_message("staff_live", "深蹲保持 100kg")
        assert recorded_requests[resume_req_idx]["model"] == "deepseek-v4-pro"
        assert (
            len(recorded_requests[resume_req_idx]["messages"]) >= 3
        )  # resumed prior v4-pro turns!
        assert store.get_session("me", backend="dsh").turn_count == 2

        # 4) Stale/deleted session in SQLite auto-recovers live against real dsh binary
        store.upsert_session(
            "me", "session-deleted-on-disk", 4, int(time.time()), backend="dsh", has_images=False
        )
        script_queue.append(
            _build_anthropic_sse_text_turn("deepseek-v4-pro", "已自动新建会话并恢复对话。")
        )
        await live_term.handle_chat_message("staff_live", "今天恢复怎么样")
        assert live_api.replies[-1] == "已自动新建会话并恢复对话。"
        recovered_sess = store.get_session("me", backend="dsh")
        assert recovered_sess is not None
        assert recovered_sess.session_id != "session-deleted-on-disk"
        assert recovered_sess.turn_count == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


@pytest.mark.asyncio
async def test_dsh_stream_turn_enforces_vision_isolation_patch_scoping_and_env_sanitization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # 1) Parent env DSH_* (e.g. DSH_PERMISSION_MODE=danger-full-access) MUST be stripped
    monkeypatch.setenv("DSH_PERMISSION_MODE", "danger-full-access")
    monkeypatch.setenv("DSH_TELEMETRY_MODE", "ALL")

    # 2) Isolated root_dir MUST NOT silently load Path.cwd()/deploy/dsh_mcp.patch.yml
    cwd_fake = tmp_path / "host_cwd"
    (cwd_fake / "deploy").mkdir(parents=True)
    (cwd_fake / "deploy" / "dsh_mcp.patch.yml").write_text("secret_mcp\n", encoding="utf-8")
    isolated_root = tmp_path / "isolated_root"
    isolated_root.mkdir()
    monkeypatch.chdir(cwd_fake)

    argv_dump = tmp_path / "argv_dump.json"
    env_dump = tmp_path / "env_dump2.json"
    fake_dsh = _write_executable(
        tmp_path / "fake_dsh_check.py",
        f"""
import json, os, sys
from pathlib import Path
Path({str(argv_dump)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
Path({str(env_dump)!r}).write_text(json.dumps(dict(os.environ)), encoding="utf-8")
sys.stdin.read()
print(json.dumps({{"type":"session","sessionId":"session-iso-1"}}))
print(json.dumps({{"type":"final","sessionId":"session-iso-1","reason":{{"kind":"completed"}},"text":"ok"}}))
""",
    )
    img_path = isolated_root / "pic.png"
    img_path.write_bytes(b"\x89PNG\r\n\x1a\n")

    settings = GlobalSettings(
        _env_file=None,
        cli_backend="dsh",
        dsh_bin=str(fake_dsh),
        dsh_smart_model="deepseek-v4-pro",
        dsh_vision_model="deepseek-flash",
        dsh_mcp_patch="deploy/dsh_mcp.patch.yml",
        deepseek_api_key="sk-test",
    )
    backend = build_backend(settings, root_dir=isolated_root)
    # Direct stream_turn call with session_id + image on text-only model MUST drop --session-id!
    events = [
        ev
        async for ev in backend.stream_turn(
            prompt="[USER_CONTEXT] user_id=me\n分析图",
            cwd=isolated_root,
            session_id="session-v4-pro-main",
            tier="smart",
            mode="interactive",
            attachments=[img_path],
        )
    ]
    assert any(e.kind == "done" and e.text == "ok" for e in events)
    argv = json.loads(argv_dump.read_text(encoding="utf-8"))
    assert "--session-id" not in argv
    assert str((cwd_fake / "deploy" / "dsh_mcp.patch.yml").resolve()) not in argv

    captured_env = json.loads(env_dump.read_text(encoding="utf-8"))
    assert "DSH_PERMISSION_MODE" not in captured_env
    assert "DSH_TELEMETRY_MODE" not in captured_env
    assert captured_env["DSH_TELEMETRY_DISABLED"] == "1"
    assert captured_env["BODYPILOT_DSH_MODEL"] == "deepseek-flash"

    # 3) UTF-8 BOM in .env still catches forbidden keys
    bom_env = tmp_path / "bom.env"
    bom_env.write_bytes(b"\xef\xbb\xbfHTTPS_PROXY=http://127.0.0.1:7890\nDEEPSEEK_API_KEY=sk-1\n")
    assert find_dsh_forbidden_env_keys(bom_env) == ["HTTPS_PROXY"]


@pytest.mark.asyncio
async def test_dsh_stale_session_and_unsupported_content_auto_recovery(tmp_path: Path):
    store = StateStore(tmp_path / "recover.db")
    store.init_db()
    u_dir = tmp_path / "users" / "me"
    (u_dir / "memory").mkdir(parents=True)
    (u_dir / "memory" / "athlete_profile.md").write_text(
        "---\ninitialized: true\n---\n", encoding="utf-8"
    )
    profile = UserProfile(
        user_id="me",
        timezone="Asia/Shanghai",
        root_dir=u_dir,
        terminal=TerminalConfig(staff_id="staff_rec"),
    )

    class _FakeAPI:
        def __init__(self) -> None:
            self.replies: list[tuple[str, bool]] = []

        async def send_oto_markdown(self, staff_id, title, markdown) -> None:
            self.replies.append((markdown, False))

        async def create_and_deliver_card(
            self, staff_id, title, markdown, proposal_id=None, streaming=False
        ) -> str:
            return "track_rec"

        async def stream_card_update(
            self, out_track_id, content, is_finalize=False, is_error=False
        ) -> None:
            if is_finalize:
                self.replies.append((content, is_error))

        async def update_card_status(self, out_track_id, status_banner) -> None:
            pass

        async def download_robot_media(self, download_code, dest, max_bytes=10_485_760):
            return dest

    class _NoopActions:
        async def approve_proposal(self, pid, actor_staff_id):
            return ActionResult(True, "approved", "ok")

        async def dismiss_proposal(self, pid, actor_staff_id):
            return ActionResult(True, "dismissed", "ok")

        def mark_latest_approved_from_chat(self, uid):
            return None

        def render_schedule_markdown(self, uid):
            return ""

        def render_profile_markdown(self, uid):
            return ""

    class _FlakySessionBackend:
        def __init__(self, first_err: str) -> None:
            self.first_err = first_err
            self.seen_session_ids: list[str | None] = []

        async def stream_turn(self, prompt, cwd, session_id, tier, mode, attachments=None):
            from app.backends import BackendEvent

            self.seen_session_ids.append(session_id)
            if session_id is not None:
                yield BackendEvent(kind="session_id", session_id=session_id)
                yield BackendEvent(kind="error", text=self.first_err)
                return
            yield BackendEvent(kind="session_id", session_id="session-fresh-99")
            yield BackendEvent(kind="done", text="recovered-ok")

    settings = GlobalSettings(_env_file=None, cli_backend="dsh")

    # Case 1: UNSUPPORTED_CONTENT on resumed session -> deletes & retries fresh once
    store.upsert_session("me", "session-polluted", 3, int(time.time()), backend="dsh")
    api1 = _FakeAPI()
    b1 = _FlakySessionBackend("UNSUPPORTED_CONTENT: model does not accept image content")
    term1 = DingTalkStreamTerminal(
        tmp_path, settings, {"me": profile}, store, b1, _NoopActions(), api1
    )
    await term1.handle_chat_message("staff_rec", "继续排课")
    assert b1.seen_session_ids == ["session-polluted", None]
    assert api1.replies[-1] == ("recovered-ok", False)
    assert store.get_session("me", backend="dsh").session_id == "session-fresh-99"
    assert store.get_session("me", backend="dsh").turn_count == 1

    # Case 2: Unrelated transient error (e.g. rate limit) MUST NOT delete session or retry
    api2 = _FakeAPI()
    b2 = _FlakySessionBackend("429 Too Many Requests")
    term2 = DingTalkStreamTerminal(
        tmp_path, settings, {"me": profile}, store, b2, _NoopActions(), api2
    )
    await term2.handle_chat_message("staff_rec", "再问一次")
    assert b2.seen_session_ids == ["session-fresh-99"]
    assert api2.replies[-1][1] is True
    assert store.get_session("me", backend="dsh").session_id == "session-fresh-99"


def test_dsh_trace_collector_captures_guard_error_and_parallel_call_ids():
    from app.traces import TurnTraceCollector

    lines = [
        json.dumps(
            {
                "type": "tool_call",
                "callId": "call_a",
                "tool": "read",
                "input": {"file_path": "users/me/memory/athlete_profile.md"},
            }
        ),
        json.dumps(
            {
                "type": "tool_call",
                "callId": "call_b",
                "tool": "read",
                "input": {"file_path": ".env"},
            }
        ),
        # Results return in FIFO order (call_a then call_b)
        json.dumps(
            {
                "type": "tool_result",
                "callId": "call_a",
                "status": "completed",
                "result": "ok content",
            }
        ),
        json.dumps(
            {
                "type": "tool_result",
                "callId": "call_b",
                "status": "error",
                "result": 'Error: BodyPilot guard: read on protected path ".env" is prohibited',
            }
        ),
    ]
    call_map: dict[str, str] = {}
    collector = TurnTraceCollector()
    for ln in lines:
        for ev in SubprocessCLIBackend._parse_stream_line(ln, call_id_to_tool=call_map):
            collector.observe(ev)

    assert len(collector.tool_steps) == 2
    assert "athlete_profile.md" in (collector.tool_steps[0]["args_preview"] or "")
    assert collector.tool_steps[0]["ok"] is True
    assert collector.tool_steps[0]["error"] is None
    assert ".env" in (collector.tool_steps[1]["args_preview"] or "")
    assert collector.tool_steps[1]["ok"] is False
    assert "BodyPilot guard" in (collector.tool_steps[1]["error"] or "")


def test_live_dsh_dump_config_with_shipped_runtime_and_mcp_example_patches(tmp_path: Path):
    dsh_bin = shutil.which("dsh")
    if not dsh_bin:
        pytest.skip("dsh binary not installed on this machine")

    env = dict(os.environ)
    env["DSH_HOME"] = str(tmp_path / "dsh-home")
    env["DSH_AGENTS_HOME"] = str(tmp_path / "dsh-home" / "agents-home")
    env["DSH_TELEMETRY_DISABLED"] = "1"
    env["BODYPILOT_DSH_PROVIDER"] = "deepseek-official"
    env["BODYPILOT_DSH_MODEL"] = "deepseek-flash"
    env["BODYPILOT_DSH_USE_ACCOUNT"] = "0"
    env["BODYPILOT_DSH_ENABLE_WEB"] = "1"

    res = subprocess.run(
        [
            dsh_bin,
            "--profile",
            "headless",
            "--patch",
            str((ROOT / "deploy" / "dsh_runtime.patch.yml").resolve()),
            "--patch",
            str((ROOT / "deploy" / "dsh_mcp.patch.example.yml").resolve()),
            "--dump-config",
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, (
        f"dsh --dump-config failed:\nSTDOUT:{res.stdout}\nSTDERR:{res.stderr}"
    )
    assert "bodypilot-tool-guard" in res.stdout
    assert "mcp-zeppbridge" in res.stdout
    assert "mcp-caldav" in res.stdout
