from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import signal
import stat
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

import httpx

from app.config import GlobalSettings
from app.state import SessionState

logger = logging.getLogger(__name__)

# Note: agy --settings replaces permissions.deny completely while preserving permissions.allow.
# Therefore command(*) MUST be included here so background runs cannot shell out either.
PROPOSAL_ONLY_DENY_SETTINGS = json.dumps(
    {
        "permissions": {
            "deny": [
                "command(*)",
                "mcp(zeppbridge/publish_training_plan)",
                "mcp(caldav-mcp/create_event)",
                "mcp(caldav-mcp/update_event)",
                "mcp(caldav-mcp/delete_event)",
            ]
        }
    },
    separators=(",", ":"),
)

CLAUDE_PROPOSAL_DISALLOWED = (
    "Bash,"
    "mcp__zeppbridge__publish_training_plan,"
    "mcp__caldav-mcp__create_event,"
    "mcp__caldav-mcp__update_event,"
    "mcp__caldav-mcp__delete_event"
)

# Exact bootstrap names & prefixes rejected by @deepseek-ai/dsh-app-boot in project .env files.
DSH_FORBIDDEN_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USERPROFILE",
        "SHELL",
        "NODE_OPTIONS",
        "NODE_PATH",
        "NODE_EXTRA_CA_CERTS",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "LD_AUDIT",
        "BASH_ENV",
        "ENV",
        "SHELLOPTS",
        "BASHOPTS",
        "PERL5OPT",
        "PERL5LIB",
        "PYTHONSTARTUP",
        "PYTHONPATH",
        "RUBYOPT",
        "RUBYLIB",
        "JAVA_TOOL_OPTIONS",
        "_JAVA_OPTIONS",
        "JDK_JAVA_OPTIONS",
        "PYTHONHOME",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_EXTERNAL_DIFF",
        "GIT_PAGER",
        "GIT_EDITOR",
        "GIT_ASKPASS",
        "SSH_ASKPASS",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_COUNT",
        "EDITOR",
        "VISUAL",
        "PAGER",
        "BROWSER",
        "DEEPSEEK_BASE_URL",
        "DEEPSEEK_SEARCH_BASE_URL",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_TLS_REJECT_UNAUTHORIZED",
    }
)
DSH_FORBIDDEN_ENV_PREFIXES = ("DSH_", "XDG_", "DYLD_", "BASH_FUNC_")

_PROMPT_USER_ID_RE = re.compile(
    r"^\[(?:USER_CONTEXT|AUTO_WORKOUT_REVIEW|AUTO_MORNING_REPORT)\]"
    r"\s+user_id=([A-Za-z0-9][A-Za-z0-9._-]*)(?=[\s;]|$)"
)
_PROPOSAL_FENCE_RE = re.compile(r"```proposal\s*\n(.*?)```", re.DOTALL)
_STREAM_READER_LIMIT = 4 * 1024 * 1024  # 4 MiB per NDJSON line
_REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass
class BackendEvent:
    kind: Literal["session_id", "tool_call", "tool_result", "text_delta", "done", "error"]
    text: str = ""
    session_id: str | None = None
    tool_name: str | None = None
    tool_ok: bool = True
    raw: dict[str, Any] | None = None


@dataclass
class ExtractedProposal:
    summary: str
    publish_watch: bool
    calendar_changes: list[dict[str, Any]]
    raw_json: str


def extract_proposal_block(text: str) -> ExtractedProposal | None:
    matches = _PROPOSAL_FENCE_RE.findall(text)
    if not matches:
        return None
    raw_block = matches[-1].strip()
    try:
        data = json.loads(raw_block)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    summary = str(data.get("summary") or "").strip()
    if not summary:
        return None
    publish_watch = bool(data.get("publish_watch", False))
    changes = data.get("calendar_changes")
    if not isinstance(changes, list):
        changes = []
    return ExtractedProposal(
        summary=summary,
        publish_watch=publish_watch,
        calendar_changes=changes,
        raw_json=json.dumps(data, ensure_ascii=False),
    )


def strip_proposal_block(text: str) -> str:
    return _PROPOSAL_FENCE_RE.sub("", text).strip()


def should_rotate_session(
    session: SessionState | None,
    now_ts: int,
    max_turns: int = 25,
    tz_name: str = "Asia/Shanghai",
) -> bool:
    if session is None:
        return True
    if session.turn_count >= max_turns:
        return True
    tz = ZoneInfo(tz_name)
    prev_dt = datetime.fromtimestamp(session.rotated_at, tz=tz)
    now_dt = datetime.fromtimestamp(now_ts, tz=tz)
    return prev_dt.isocalendar()[:2] != now_dt.isocalendar()[:2]


class CLIBackend(Protocol):
    def build_command(
        self,
        prompt: str,
        session_id: str | None,
        tier: Literal["fast", "smart"],
        mode: Literal["interactive", "proposal_only"],
    ) -> list[str]: ...

    def stream_turn(
        self,
        prompt: str,
        cwd: Path,
        session_id: str | None,
        tier: Literal["fast", "smart"],
        mode: Literal["interactive", "proposal_only"],
        attachments: list[Path] | None = None,
    ) -> AsyncIterator[BackendEvent]: ...

    async def health_check(self) -> tuple[bool, str]: ...


def _format_prompt_with_attachments(
    prompt: str, attachments: list[Path] | None, backend: str = ""
) -> str:
    if not attachments:
        return prompt
    if backend == "dsh":
        header = (
            "附带本地图片文件（请优先使用 `read_image` 工具直接读取图片分析，不要用文本 `read`）："
        )
    else:
        header = "附带本地图片文件（请直接读取分析）："
    lines = [prompt, "", header]
    for path in attachments:
        lines.append(f"- {path}")
    return "\n".join(lines)


def _extract_tool_label(tool_name: str, tool_info: dict[str, Any] | None) -> str:
    """Resolve real MCP tool name even when agy proxies it through call_mcp_tool."""
    if not tool_info or not isinstance(tool_info, dict):
        return tool_name
    params = tool_info.get("parameters") or tool_info.get("arguments") or {}
    if isinstance(params, dict):
        nested_tool = params.get("tool") or params.get("tool_name") or params.get("name")
        nested_server = params.get("server") or params.get("server_name")
        if nested_tool:
            return f"{nested_server}/{nested_tool}" if nested_server else str(nested_tool)
    return str(tool_info.get("name") or tool_name)


def find_dsh_forbidden_env_keys(env_path: Path) -> list[str]:
    """Scan a project .env file for keys that cause dsh-app-boot to exit 1 on launch."""
    if not env_path.is_file():
        return []
    found: list[str] = []
    seen: set[str] = set()
    try:
        content = env_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") or line.startswith("export\t"):
            line = line[6:].strip()
        if "=" not in line:
            continue
        key = line.split("=", 1)[0].strip()
        if not key:
            continue
        upper = key.upper()
        if upper in DSH_FORBIDDEN_ENV_NAMES or any(
            upper.startswith(prefix) for prefix in DSH_FORBIDDEN_ENV_PREFIXES
        ):
            if key not in seen:
                seen.add(key)
                found.append(key)
    return found


def dsh_model_supports_vision(model: str, settings: GlobalSettings) -> bool:
    normalized = model.strip().lower()
    if not normalized:
        return False
    capable = {
        item.strip().lower()
        for item in settings.dsh_vision_capable_models.split(",")
        if item.strip()
    }
    return normalized in capable


def should_isolate_vision_turn(
    settings: GlobalSettings,
    tier: Literal["fast", "smart"],
    attachments: list[Path] | None,
) -> bool:
    """Return True when a dsh image turn must run in an isolated session to avoid session lock."""
    if settings.cli_backend != "dsh" or not attachments:
        return False
    active_model = settings.dsh_fast_model if tier == "fast" else settings.dsh_smart_model
    return not dsh_model_supports_vision(active_model, settings)


def session_incompatible_with_model(
    settings: GlobalSettings,
    session: SessionState | None,
    tier: Literal["fast", "smart"],
) -> bool:
    """Return True when a persisted dsh session holds images but the active model is text-only."""
    if settings.cli_backend != "dsh" or session is None or not session.has_images:
        return False
    active_model = settings.dsh_fast_model if tier == "fast" else settings.dsh_smart_model
    return not dsh_model_supports_vision(active_model, settings)


def is_dsh_session_recovery_error(error_text: str) -> bool:
    """Return True when a resumed dsh session failed due to stale/incompatible session state."""
    lower = error_text.lower()
    if "unsupported_content" in lower:
        return True
    if "does not exist" in lower and "--session-id" in lower:
        return True
    if "session " in lower and ("cannot be adopted" in lower or "was recorded in " in lower):
        return True
    return False


def resolve_backend_model(
    settings: GlobalSettings,
    tier: Literal["fast", "smart"],
    attachments: list[Path] | None = None,
) -> str:
    if settings.cli_backend == "dsh":
        base = settings.dsh_fast_model if tier == "fast" else settings.dsh_smart_model
        if attachments and not dsh_model_supports_vision(base, settings):
            return settings.dsh_vision_model.strip() or "deepseek-flash"
        return base
    if settings.cli_backend == "agy":
        return settings.agy_fast_model if tier == "fast" else settings.agy_smart_model
    if settings.cli_backend == "gemini":
        return settings.gemini_fast_model if tier == "fast" else settings.gemini_smart_model
    return ""


def _extract_prompt_user_id(prompt: str) -> str:
    match = _PROMPT_USER_ID_RE.match(prompt)
    return match.group(1) if match else ""


async def _terminate_process_tree(proc: asyncio.subprocess.Process, grace_sec: float = 3.0) -> None:
    if proc.returncode is not None:
        return
    if os.name == "posix" and proc.pid:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            try:
                proc.terminate()
            except ProcessLookupError:
                return
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace_sec)
            return
        except TimeoutError:
            pass
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                proc.kill()
            except ProcessLookupError:
                return
        await proc.wait()
        return

    try:
        proc.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_sec)
        return
    except TimeoutError:
        pass
    try:
        proc.kill()
    except ProcessLookupError:
        return
    await proc.wait()


def _format_dsh_final_error(reason: Any) -> str:
    if not isinstance(reason, dict):
        return "dsh turn ended without completion reason"
    kind = str(reason.get("kind") or "unknown")
    err = reason.get("error")
    if isinstance(err, dict):
        code = str(err.get("code") or "").strip()
        msg = str(err.get("message") or "").strip()
        if code and msg:
            return f"{code}: {msg}"
        if msg:
            return msg
        if code:
            return code
    elif isinstance(err, str) and err.strip():
        return err.strip()
    msg = str(reason.get("message") or "").strip()
    if msg:
        return msg
    return f"dsh turn ended with reason={kind}"


class SubprocessCLIBackend:
    def __init__(
        self,
        settings: GlobalSettings,
        timeout_sec: float = 300.0,
        root_dir: Path | None = None,
    ) -> None:
        self.settings = settings
        self.timeout_sec = timeout_sec
        self.root_dir = root_dir

    def _model_for(
        self, tier: Literal["fast", "smart"], attachments: list[Path] | None = None
    ) -> str:
        return resolve_backend_model(self.settings, tier, attachments=attachments)

    def _resolve_patch_path(
        self,
        raw_path: str,
        cwd: Path | None = None,
        *,
        fallback_to_repo: bool = False,
    ) -> Path | None:
        cleaned = raw_path.strip()
        if not cleaned:
            return None
        candidate = Path(cleaned).expanduser()
        if candidate.is_absolute():
            return candidate
        bases: list[Path] = []
        if self.root_dir is not None:
            bases.append(self.root_dir)
        if cwd is not None and cwd not in bases:
            bases.append(cwd)
        if not bases:
            bases.append(Path.cwd())
        if fallback_to_repo and _REPO_ROOT not in bases:
            bases.append(_REPO_ROOT)
        for base in bases:
            resolved = (base / candidate).resolve()
            if resolved.is_file():
                return resolved
        default_base = bases[0]
        return (default_base / candidate).resolve()

    def _resolve_dsh_home(self, cwd: Path | None = None) -> Path:
        configured = self.settings.dsh_home.strip()
        if configured:
            p = Path(configured).expanduser()
            if p.is_absolute():
                return p
            base = self.root_dir or cwd or Path.cwd()
            return (base / p).resolve()
        if self.settings.dsh_use_account:
            inherited = os.environ.get("DSH_HOME", "").strip()
            if inherited:
                return Path(inherited).expanduser().resolve()
            return (Path.home() / ".dsh").resolve()
        base = self.root_dir or cwd or Path.cwd()
        return (base / "state" / "dsh-home").resolve()

    def build_command(
        self,
        prompt: str,
        session_id: str | None,
        tier: Literal["fast", "smart"],
        mode: Literal["interactive", "proposal_only"],
        cwd: Path | None = None,
    ) -> list[str]:
        backend = self.settings.cli_backend
        model = self._model_for(tier)
        use_session = session_id if mode == "interactive" else None

        if backend == "dsh":
            # Launcher flags MUST precede headless app flags (--json, --permission-mode, ...).
            cmd = [self.settings.dsh_bin, "--profile", "headless"]
            runtime_patch = self._resolve_patch_path(
                self.settings.dsh_runtime_patch, cwd=cwd, fallback_to_repo=True
            )
            if runtime_patch is not None:
                cmd.extend(["--patch", str(runtime_patch)])
            mcp_patch = self._resolve_patch_path(
                self.settings.dsh_mcp_patch, cwd=cwd, fallback_to_repo=False
            )
            if mcp_patch is not None and mcp_patch.is_file():
                cmd.extend(["--patch", str(mcp_patch)])
            cmd.extend(
                [
                    "--json",
                    "--permission-mode",
                    "workspace-write",
                    "--approval-policy",
                    "never",
                ]
            )
            if use_session:
                cmd.extend(["--session-id", use_session])
            cmd.append("-")
            return cmd

        if backend == "agy":
            cmd = [
                self.settings.agy_bin,
                "-p",
                prompt,
                "--model",
                model,
                "--output-format",
                "stream-json",
            ]
            if use_session:
                cmd.extend(["--conversation", use_session])
            if mode == "proposal_only":
                cmd.extend(["--settings", PROPOSAL_ONLY_DENY_SETTINGS])
            return cmd

        if backend == "gemini":
            if mode == "proposal_only":
                logger.info("gemini backend relies on ~/.gemini/policies/ for proposal_only deny")
            cmd = [
                self.settings.gemini_bin,
                "-p",
                prompt,
                "-m",
                model,
                "--output-format",
                "stream-json",
                "--skip-trust",
            ]
            if use_session:
                cmd.extend(["--resume", use_session])
            return cmd

        if backend == "claude":
            cmd = [
                self.settings.claude_bin,
                "-p",
                prompt,
                "--output-format",
                "stream-json",
                "--verbose",
            ]
            if use_session:
                cmd.extend(["--resume", use_session])
            if mode == "proposal_only":
                cmd.extend(["--disallowedTools", CLAUDE_PROPOSAL_DISALLOWED])
            return cmd

        if backend == "custom":
            tpl = self.settings.custom_cli_cmd_template.strip()
            if not tpl:
                raise ValueError("CUSTOM_CLI_CMD_TEMPLATE is required when CLI_BACKEND=custom")
            # Tokenize template BEFORE substituting untrusted user prompt to prevent injection
            tokens = shlex.split(tpl)
            subs = {
                "{prompt}": prompt,
                "{session_id}": use_session or "",
                "{model}": model,
                "{mode}": mode,
            }
            rendered: list[str] = []
            for tok in tokens:
                val = tok
                for placeholder, replacement in subs.items():
                    if placeholder in val:
                        val = val.replace(placeholder, replacement)
                rendered.append(val)
            return rendered

        raise ValueError(f"Unsupported subprocess backend: {backend}")

    def _build_env(
        self,
        *,
        cwd: Path | None = None,
        mode: Literal["interactive", "proposal_only"] = "interactive",
        model: str = "",
        user_id: str = "",
    ) -> dict[str, str]:
        env = dict(os.environ)
        if self.settings.https_proxy:
            env["HTTPS_PROXY"] = self.settings.https_proxy
            env["https_proxy"] = self.settings.https_proxy
        if self.settings.no_proxy:
            env["NO_PROXY"] = self.settings.no_proxy
            env["no_proxy"] = self.settings.no_proxy
        if self.settings.cli_backend == "dsh":
            dsh_home = self._resolve_dsh_home(cwd)
            for key in [k for k in env if k.upper().startswith("DSH_")]:
                del env[key]
            if self.settings.deepseek_api_key:
                env["DEEPSEEK_API_KEY"] = self.settings.deepseek_api_key
            if self.settings.deepseek_base_url:
                env["DEEPSEEK_BASE_URL"] = self.settings.deepseek_base_url
            env["DSH_TELEMETRY_DISABLED"] = "1"
            agents_home = dsh_home / "agents-home"
            try:
                if not dsh_home.exists():
                    dsh_home.mkdir(parents=True, mode=0o700, exist_ok=True)
                agents_home.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                logger.warning("Failed ensuring DSH_HOME directories at %s: %s", dsh_home, exc)
            env["DSH_HOME"] = str(dsh_home)
            env["DSH_AGENTS_HOME"] = str(agents_home)
            env["BODYPILOT_DSH_PROVIDER"] = (
                "deepseek-account" if self.settings.dsh_use_account else "deepseek-official"
            )
            env["BODYPILOT_DSH_MODEL"] = model or self.settings.dsh_smart_model
            env["BODYPILOT_DSH_USE_ACCOUNT"] = "1" if self.settings.dsh_use_account else "0"
            env["BODYPILOT_DSH_ENABLE_WEB"] = "1" if self.settings.dsh_enable_web else "0"
            env["BODYPILOT_DSH_MODE"] = mode
            workspace = (cwd or self.root_dir or Path.cwd()).resolve()
            env["BODYPILOT_DSH_WORKSPACE_ROOT"] = str(workspace)
            env["BODYPILOT_DSH_USER_ID"] = user_id
        return env

    @staticmethod
    def _parse_agy_event(obj: dict[str, Any]) -> list[BackendEvent]:
        events: list[BackendEvent] = []
        ev_name = str(obj.get("event") or "").lower()

        sid = obj.get("conversation_id") or obj.get("conversationId")
        if sid and isinstance(sid, str):
            events.append(BackendEvent(kind="session_id", session_id=sid, raw=obj))

        if ev_name == "step_update":
            su = obj.get("step_update")
            if not isinstance(su, dict):
                return events
            if not sid and isinstance(su.get("conversation_id"), str):
                events.append(BackendEvent(kind="session_id", session_id=su["conversation_id"]))
            step_type = str(su.get("step_type") or "").lower()
            state = str(su.get("state") or "").upper()
            if step_type == "agent_response":
                delta = su.get("text_delta") or su.get("text") or ""
                if isinstance(delta, str) and delta:
                    events.append(BackendEvent(kind="text_delta", text=delta, raw=obj))
            elif step_type == "tool":
                tool_info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else None
                raw_name = str(su.get("tool_name") or "")
                label = _extract_tool_label(raw_name, tool_info)
                if state in ("DONE", "ERROR"):
                    has_err = state == "ERROR" or bool(tool_info and tool_info.get("error"))
                    events.append(
                        BackendEvent(
                            kind="tool_result", tool_name=label, tool_ok=not has_err, raw=obj
                        )
                    )
                else:
                    events.append(BackendEvent(kind="tool_call", tool_name=label, raw=obj))
            return events

        if ev_name == "result":
            res = obj.get("result")
            if not isinstance(res, dict):
                return events
            if not sid and isinstance(res.get("conversation_id"), str):
                events.append(BackendEvent(kind="session_id", session_id=res["conversation_id"]))
            status = str(res.get("status") or "SUCCESS").upper()
            response_text = str(res.get("response") or "")
            denied = res.get("denied_actions") or []
            if status != "SUCCESS":
                err = str(res.get("error") or response_text or f"agy status={status}")
                events.append(BackendEvent(kind="error", text=err, raw=obj))
            elif denied and not response_text.strip():
                events.append(
                    BackendEvent(
                        kind="error",
                        text=f"Permission denied actions: {json.dumps(denied, ensure_ascii=False)}",
                        raw=obj,
                    )
                )
            else:
                events.append(BackendEvent(kind="done", text=response_text, raw=obj))
            return events

        if ev_name == "error":
            err = str(obj.get("error") or obj.get("message") or "agy stream error")
            events.append(BackendEvent(kind="error", text=err, raw=obj))
            return events

        return events

    @staticmethod
    def _parse_stream_line(
        line: str,
        call_id_to_tool: dict[str, str] | None = None,
        usage_acc: dict[str, int] | None = None,
    ) -> list[BackendEvent]:
        stripped = line.strip()
        if not stripped or not stripped.startswith("{"):
            return []
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            return []
        if not isinstance(obj, dict):
            return []

        if "event" in obj:
            return SubprocessCLIBackend._parse_agy_event(obj)

        events: list[BackendEvent] = []
        ev_type = str(obj.get("type") or "").lower()

        if ev_type == "thinking":
            return []

        if ev_type == "status":
            if (
                str(obj.get("phase") or "").lower() == "step_end"
                and isinstance(obj.get("usage"), dict)
                and usage_acc is not None
            ):
                for key in (
                    "inputTokens",
                    "outputTokens",
                    "totalTokens",
                    "cacheReadTokens",
                    "cacheWriteTokens",
                    "reasoningTokens",
                ):
                    val = obj["usage"].get(key)
                    if isinstance(val, int) and not isinstance(val, bool):
                        usage_acc[key] = usage_acc.get(key, 0) + val
            return []

        sid = (
            obj.get("sessionId")
            or obj.get("session_id")
            or obj.get("conversation_id")
            or obj.get("conversationId")
        )
        if sid and isinstance(sid, str):
            events.append(BackendEvent(kind="session_id", session_id=sid, raw=obj))

        if ev_type == "session":
            return events

        if ev_type == "text":
            text = obj.get("text")
            if isinstance(text, str) and text:
                events.append(BackendEvent(kind="text_delta", text=text, raw=obj))
            return events

        if ev_type in ("tool_call", "tool_use"):
            name = str(obj.get("name") or obj.get("tool") or "")
            call_id = obj.get("callId") or obj.get("call_id")
            if call_id_to_tool is not None and isinstance(call_id, str) and call_id and name:
                call_id_to_tool[call_id] = name
            events.append(BackendEvent(kind="tool_call", tool_name=name, raw=obj))
            return events

        if ev_type == "tool_result":
            name = str(obj.get("name") or obj.get("tool") or "")
            call_id = obj.get("callId") or obj.get("call_id")
            if not name and call_id_to_tool is not None and isinstance(call_id, str):
                name = call_id_to_tool.get(call_id, "")
            status = str(obj.get("status") or "").lower()
            is_err = status == "error" or bool(obj.get("is_error") or obj.get("error"))
            events.append(
                BackendEvent(kind="tool_result", tool_name=name, tool_ok=not is_err, raw=obj)
            )
            return events

        if ev_type in ("message", "assistant", "content_block_delta"):
            # Handle Claude nested message.content[] blocks
            msg = obj.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                for block in msg["content"]:
                    if not isinstance(block, dict):
                        continue
                    btype = str(block.get("type") or "").lower()
                    if btype == "text" and isinstance(block.get("text"), str) and block["text"]:
                        events.append(BackendEvent(kind="text_delta", text=block["text"], raw=obj))
                    elif btype == "tool_use":
                        raw_block = (
                            {**block, "usage": msg["usage"]}
                            if isinstance(msg.get("usage"), dict)
                            else block
                        )
                        events.append(
                            BackendEvent(
                                kind="tool_call",
                                tool_name=str(block.get("name") or ""),
                                raw=raw_block,
                            )
                        )
                return events

            delta = obj.get("delta") or obj.get("text") or obj.get("content") or ""
            if isinstance(delta, str) and delta:
                events.append(BackendEvent(kind="text_delta", text=delta, raw=obj))
            return events

        if ev_type == "final":
            raw_final = dict(obj)
            if usage_acc and "usage" not in raw_final:
                raw_final["usage"] = dict(usage_acc)
            reason = obj.get("reason")
            if isinstance(reason, dict) and reason.get("kind") == "completed":
                events.append(
                    BackendEvent(kind="done", text=str(obj.get("text") or ""), raw=raw_final)
                )
            else:
                events.append(
                    BackendEvent(
                        kind="error",
                        text=_format_dsh_final_error(reason),
                        raw=raw_final,
                    )
                )
            return events

        if ev_type == "result":
            final_text = str(obj.get("response") or obj.get("result") or obj.get("text") or "")
            if obj.get("is_error"):
                events.append(BackendEvent(kind="error", text=final_text or "CLI error", raw=obj))
            else:
                events.append(BackendEvent(kind="done", text=final_text, raw=obj))
            return events

        if ev_type == "error":
            err_msg = str(obj.get("error") or obj.get("message") or "Unknown CLI error")
            events.append(BackendEvent(kind="error", text=err_msg, raw=obj))
            return events

        return events

    async def stream_turn(
        self,
        prompt: str,
        cwd: Path,
        session_id: str | None,
        tier: Literal["fast", "smart"],
        mode: Literal["interactive", "proposal_only"],
        attachments: list[Path] | None = None,
    ) -> AsyncIterator[BackendEvent]:
        backend = self.settings.cli_backend
        full_prompt = _format_prompt_with_attachments(prompt, attachments, backend=backend)
        effective_model = self._model_for(tier, attachments=attachments)
        effective_session_id = (
            None if should_isolate_vision_turn(self.settings, tier, attachments) else session_id
        )
        user_id = _extract_prompt_user_id(prompt)
        cmd = self.build_command(
            full_prompt, session_id=effective_session_id, tier=tier, mode=mode, cwd=cwd
        )
        use_stdin = backend == "dsh"
        env = self._build_env(cwd=cwd, mode=mode, model=effective_model, user_id=user_id)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.PIPE if use_stdin else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=(os.name == "posix"),
                limit=_STREAM_READER_LIMIT,
            )
        except FileNotFoundError:
            yield BackendEvent(kind="error", text=f"CLI binary not found: {cmd[0]}")
            return

        assert proc.stdout is not None and proc.stderr is not None
        stderr_buf: list[bytes] = []

        async def _drain_stderr() -> None:
            while True:
                chunk = await proc.stderr.read(8192)
                if not chunk:
                    break
                if sum(len(b) for b in stderr_buf) < 65536:
                    stderr_buf.append(chunk)

        stderr_task = asyncio.create_task(_drain_stderr())
        collected_chunks: list[str] = []
        call_id_to_tool: dict[str, str] = {}
        usage_acc: dict[str, int] = {}
        emitted_terminal = False

        try:
            async with asyncio.timeout(self.timeout_sec):
                if use_stdin and proc.stdin is not None:
                    try:
                        proc.stdin.write(full_prompt.encode("utf-8"))
                        await proc.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    finally:
                        try:
                            proc.stdin.close()
                        except Exception:
                            pass

                while True:
                    raw_line = await proc.stdout.readline()
                    if not raw_line:
                        break
                    decoded = raw_line.decode("utf-8", errors="replace")
                    for ev in self._parse_stream_line(
                        decoded, call_id_to_tool=call_id_to_tool, usage_acc=usage_acc
                    ):
                        if ev.kind == "text_delta":
                            collected_chunks.append(ev.text)
                        elif ev.kind in ("done", "error"):
                            emitted_terminal = True
                        yield ev
                await proc.wait()
                await stderr_task
        except TimeoutError:
            await _terminate_process_tree(proc)
            stderr_task.cancel()
            await asyncio.gather(stderr_task, return_exceptions=True)
            yield BackendEvent(kind="error", text="AI CLI timed out")
            return
        except ValueError as exc:
            await _terminate_process_tree(proc)
            stderr_task.cancel()
            await asyncio.gather(stderr_task, return_exceptions=True)
            yield BackendEvent(kind="error", text=f"Stream read overflow: {exc}")
            return
        finally:
            if proc.returncode is None:
                await _terminate_process_tree(proc)
            if not stderr_task.done():
                stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)

        if proc.returncode != 0 and not emitted_terminal:
            stderr_text = b"".join(stderr_buf).decode("utf-8", errors="replace").strip()
            yield BackendEvent(
                kind="error",
                text=stderr_text or f"CLI exited with code {proc.returncode}",
            )
            return

        if not emitted_terminal:
            yield BackendEvent(kind="done", text="".join(collected_chunks))

    async def _health_check_dsh(self) -> tuple[bool, str]:
        base_dir = self.root_dir or Path.cwd()
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                self.settings.dsh_bin,
                "--version",
                cwd=str(base_dir),
                env=self._build_env(cwd=base_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=(os.name == "posix"),
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        except FileNotFoundError:
            return False, f"{self.settings.dsh_bin} binary not found"
        except TimeoutError:
            if proc is not None:
                await _terminate_process_tree(proc)
            return False, f"{self.settings.dsh_bin} --version timed out"
        except Exception as exc:
            if proc is not None and proc.returncode is None:
                await _terminate_process_tree(proc)
            return False, str(exc)

        version_out = (out or err).decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            return False, version_out or f"dsh --version failed (exit={proc.returncode})"

        forbidden = find_dsh_forbidden_env_keys(base_dir / ".env")
        if forbidden:
            return (
                False,
                f".env contains dsh-forbidden bootstrap key(s): {', '.join(forbidden)} "
                "(rename to BODYPILOT_* or export via systemd Environment=)",
            )

        if self.settings.dsh_runtime_patch.strip():
            rt_patch = self._resolve_patch_path(
                self.settings.dsh_runtime_patch, cwd=base_dir, fallback_to_repo=True
            )
            if rt_patch is None or not rt_patch.is_file():
                return False, f"dsh runtime patch not found: {self.settings.dsh_runtime_patch}"

        if self.settings.dsh_use_account:
            dsh_home = self._resolve_dsh_home(cwd=base_dir)
            cred_path = dsh_home / ".credentials.yaml"
            if not cred_path.is_file():
                return (
                    False,
                    f"DeepSeek account credentials not found at {cred_path} "
                    "(sign in to dsh or switch BODYPILOT_DSH_USE_ACCOUNT=false)",
                )
            if os.name == "posix":
                mode_bits = stat.S_IMODE(cred_path.stat().st_mode)
                if mode_bits & 0o077:
                    return (
                        False,
                        f"{cred_path} has overly broad permissions ({oct(mode_bits)}); "
                        f"run chmod 600 {cred_path}",
                    )
        else:
            api_key = (
                self.settings.deepseek_api_key.strip()
                or os.environ.get("DEEPSEEK_API_KEY", "").strip()
            )
            if not api_key:
                return (
                    False,
                    "DEEPSEEK_API_KEY is not configured "
                    "(set DEEPSEEK_API_KEY in .env or enable BODYPILOT_DSH_USE_ACCOUNT=true)",
                )

        if self.settings.dsh_mcp_patch.strip():
            mcp_patch = self._resolve_patch_path(
                self.settings.dsh_mcp_patch, cwd=base_dir, fallback_to_repo=False
            )
            if mcp_patch is None or not mcp_patch.is_file():
                return (
                    False,
                    f"dsh MCP patch not found: {self.settings.dsh_mcp_patch} "
                    "(copy deploy/dsh_mcp.patch.example.yml to deploy/dsh_mcp.patch.yml "
                    "and chmod 600)",
                )

        provider = "deepseek-account" if self.settings.dsh_use_account else "deepseek-official"
        return (
            True,
            f"dsh {version_out} (provider={provider}, model={self.settings.dsh_smart_model})",
        )

    async def health_check(self) -> tuple[bool, str]:
        if self.settings.cli_backend == "dsh":
            return await self._health_check_dsh()
        if self.settings.cli_backend != "agy":
            return True, f"backend={self.settings.cli_backend}"
        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                self.settings.agy_bin,
                "login",
                "--status",
                env=self._build_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=(os.name == "posix"),
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=15.0)
            msg = (out or err).decode("utf-8", errors="replace").strip()
            return proc.returncode == 0, msg or f"exit={proc.returncode}"
        except FileNotFoundError:
            return False, f"{self.settings.agy_bin} binary not found"
        except TimeoutError:
            if proc is not None:
                await _terminate_process_tree(proc)
            return False, f"{self.settings.agy_bin} login --status timed out"
        except Exception as exc:
            if proc is not None and proc.returncode is None:
                await _terminate_process_tree(proc)
            return False, str(exc)


class OpenCodeHTTPBackend:
    def __init__(self, settings: GlobalSettings, timeout_sec: float = 300.0) -> None:
        self.settings = settings
        self.timeout_sec = timeout_sec

    def build_command(
        self,
        prompt: str,
        session_id: str | None,
        tier: Literal["fast", "smart"],
        mode: Literal["interactive", "proposal_only"],
    ) -> list[str]:
        endpoint = "synthetic" if mode == "proposal_only" else "prompt"
        url = f"{self.settings.opencode_url}/api/session/{session_id or 'new'}/{endpoint}"
        return ["HTTP", url]

    async def stream_turn(
        self,
        prompt: str,
        cwd: Path,
        session_id: str | None,
        tier: Literal["fast", "smart"],
        mode: Literal["interactive", "proposal_only"],
        attachments: list[Path] | None = None,
    ) -> AsyncIterator[BackendEvent]:
        full_prompt = _format_prompt_with_attachments(prompt, attachments)
        auth = (
            ("opencode", self.settings.opencode_password)
            if self.settings.opencode_password
            else None
        )
        base = self.settings.opencode_url.rstrip("/")
        async with httpx.AsyncClient(timeout=self.timeout_sec, auth=auth) as client:
            sid = session_id if mode == "interactive" else None
            if not sid:
                resp = await client.post(f"{base}/api/session", json={"title": "bodypilot"})
                resp.raise_for_status()
                sid = str(resp.json().get("id"))
                yield BackendEvent(kind="session_id", session_id=sid)

            if mode == "proposal_only":
                logger.info("opencode proposal_only relies on isolated session + SKILL.md rules")
                r = await client.post(
                    f"{base}/api/session/{sid}/synthetic",
                    json={"description": "BodyPilot auto sync", "text": full_prompt},
                )
            else:
                r = await client.post(
                    f"{base}/api/session/{sid}/prompt",
                    json={"text": full_prompt},
                )
            r.raise_for_status()
            w = await client.post(f"{base}/api/experimental/session/{sid}/wait")
            w.raise_for_status()
            msgs = (await client.get(f"{base}/api/session/{sid}/message")).json()
            text = str(msgs[-1].get("text", "")) if isinstance(msgs, list) and msgs else ""
            yield BackendEvent(kind="done", text=text)

    async def health_check(self) -> tuple[bool, str]:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                r = await client.get(f"{self.settings.opencode_url.rstrip('/')}/health")
                return r.status_code < 500, f"HTTP {r.status_code}"
        except Exception as exc:
            return False, str(exc)


def build_backend(settings: GlobalSettings, root_dir: Path | None = None) -> CLIBackend:
    if settings.cli_backend == "opencode":
        return OpenCodeHTTPBackend(settings)
    return SubprocessCLIBackend(settings, root_dir=root_dir)
