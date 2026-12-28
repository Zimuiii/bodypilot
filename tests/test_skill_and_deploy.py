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
    ):
        assert required in text, f"Missing FX502VM guardrail in install_ubuntu.sh: {required}"
    assert "nvidia-driver-550-open" not in text
    assert "nvidia-driver-535-open" not in text

    coach_unit = (ROOT / "deploy" / "bodypilot.service").read_text(encoding="utf-8")
    assert "WantedBy=default.target" in coach_unit
    vnc_unit = (ROOT / "deploy" / "bodypilot-vnc.service").read_text(encoding="utf-8")
    assert "noVNC" in vnc_unit or "vnc" in vnc_unit.lower()
