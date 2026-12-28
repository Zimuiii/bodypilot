from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_skill_and_symlinks_and_mcp_naming():
    assert (ROOT / "AGENTS.md").is_file()
    assert (ROOT / "GEMINI.md").is_symlink()
    assert (ROOT / "GEMINI.md").resolve() == (ROOT / "AGENTS.md").resolve()
    assert (ROOT / "CLAUDE.md").is_symlink()
    assert (ROOT / "CLAUDE.md").resolve() == (ROOT / "AGENTS.md").resolve()

    skill = (ROOT / ".agents" / "skills" / "bodypilot-coach" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    for token in (
        "15m 恢复跑[可跳过]",
        "[BP-PLAN:",
        "-PT30M",
        "```proposal",
        "initialized",
        "body_metrics.csv",
        "14",
        "local_only",
    ):
        assert token in skill, f"Missing required rule token in SKILL.md: {token}"

    mcp_cfg = json.loads((ROOT / "deploy" / "mcp_config.example.json").read_text(encoding="utf-8"))
    servers = mcp_cfg["mcpServers"]
    assert "zeppbridge" in servers and "caldav-mcp" in servers
    for name in servers:
        assert "_" not in name

    agy_cfg = json.loads(
        (ROOT / "deploy" / "agy_settings.example.json").read_text(encoding="utf-8")
    )
    assert "permissions" in agy_cfg and "allow" in agy_cfg["permissions"]

    # Verify dsh deployment overlays & guard exist and preserve privacy/security invariants
    dsh_runtime = (ROOT / "deploy" / "dsh_runtime.patch.yml").read_text(encoding="utf-8")
    for token in (
        "session-log-deepseek",
        "session-title-llm",
        "skill-filesystem",
        "watch: false",
        "tool-bash",
        "tool-web",
        "BODYPILOT_DSH_PROVIDER",
        "BODYPILOT_DSH_MODEL",
        "BODYPILOT_DSH_USE_ACCOUNT",
        "BODYPILOT_DSH_ENABLE_WEB",
        "./dsh_tool_guard.mjs",
    ):
        assert token in dsh_runtime, f"Missing required entry in dsh_runtime.patch.yml: {token}"
    # Must NOT disable bash-sandbox (breaks permission-presets boot)
    assert "id: bash-sandbox" not in dsh_runtime

    dsh_guard = (ROOT / "deploy" / "dsh_tool_guard.mjs").read_text(encoding="utf-8")
    assert "mcp__zeppbridge__publish_training_plan" in dsh_guard
    assert "realpathSync" in dsh_guard

    dsh_mcp = (ROOT / "deploy" / "dsh_mcp.patch.example.yml").read_text(encoding="utf-8")
    assert "@deepseek-ai/dsh-mcp-client" in dsh_mcp
    assert "serverName: zeppbridge" in dsh_mcp
    assert "serverName: caldav-mcp" in dsh_mcp


def test_install_script_syntax_and_fx502vm_guardrails():
    script = ROOT / "deploy" / "install_ubuntu.sh"
    res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    text = script.read_text(encoding="utf-8")
    for required in (
        "prime-select intel",
        "HandleLidSwitch=ignore",
        "consoleblank=60",
        "charge_control_end_threshold",
        "enable-linger",
        "ZEPPBRIDGE_CREDENTIAL_STORE=file",
        "zones --set hr_reserve",
        "wifi.powersave = 2",
        "setup_24.x",
        "@deepseek-ai/dsh@",
        "caldav-mcp",
        "dsh_mcp.patch.example.yml",
        "state/dsh-home",
    ):
        assert required in text, f"Missing FX502VM/dsh guardrail in install_ubuntu.sh: {required}"
    assert "nvidia-driver-550-open" not in text
    assert "nvidia-driver-535-open" not in text

    coach_unit = (ROOT / "deploy" / "bodypilot.service").read_text(encoding="utf-8")
    assert "WantedBy=default.target" in coach_unit
    assert "DSH_TELEMETRY_DISABLED=1" in coach_unit
    vnc_unit = (ROOT / "deploy" / "bodypilot-vnc.service").read_text(encoding="utf-8")
    assert "noVNC" in vnc_unit or "vnc" in vnc_unit.lower()

    # Verify node_meets_dsh_min enforces ^24.22.3 || >=26.13.1 including prerelease suffixes
    fn_start = text.index("node_meets_dsh_min() {")
    fn_end = text.index("\n}\n", fn_start) + 3
    fn_src = text[fn_start:fn_end]
    probe = (
        fn_src
        + """
check() {
  local fake_ver="$1" expect="$2"
  node() { echo "$fake_ver"; }
  if node_meets_dsh_min; then got=0; else got=1; fi
  if [ "$got" -ne "$expect" ]; then
    echo "MISMATCH $fake_ver: expected $expect got $got" >&2
    exit 1
  fi
}
check v22.14.0 1
check v24.22.2 1
check v24.22.3 0
check v24.22.3-rc.1 0
check v24.23.0 0
check v25.1.0 1
check v26.13.0 1
check v26.13.1 0
check v27.0.0 0
"""
    )
    ver_res = subprocess.run(["bash", "-c", probe], capture_output=True, text=True)
    assert ver_res.returncode == 0, ver_res.stderr
