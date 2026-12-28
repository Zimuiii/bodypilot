from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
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

_PROPOSAL_FENCE_RE = re.compile(r"```proposal\s*\n(.*?)```", re.DOTALL)
_STREAM_READER_LIMIT = 4 * 1024 * 1024  # 4 MiB per NDJSON line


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


def _format_prompt_with_attachments(prompt: str, attachments: list[Path] | None) -> str:
    if not attachments:
        return prompt
    lines = [prompt, "", "附带本地图片文件（请直接读取分析）："]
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


def resolve_backend_model(settings: GlobalSettings, tier: Literal["fast", "smart"]) -> str:
    if settings.cli_backend == "agy":
        return settings.agy_fast_model if tier == "fast" else settings.agy_smart_model
    if settings.cli_backend == "gemini":
        return settings.gemini_fast_model if tier == "fast" else settings.gemini_smart_model
    return ""


class SubprocessCLIBackend:
    def __init__(self, settings: GlobalSettings, timeout_sec: float = 300.0) -> None:
        self.settings = settings
        self.timeout_sec = timeout_sec

    def _model_for(self, tier: Literal["fast", "smart"]) -> str:
        return resolve_backend_model(self.settings, tier)

    def build_command(
        self,
        prompt: str,
        session_id: str | None,
        tier: Literal["fast", "smart"],
        mode: Literal["interactive", "proposal_only"],
    ) -> list[str]:
        backend = self.settings.cli_backend
        model = self._model_for(tier)
        use_session = session_id if mode == "interactive" else None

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

    def _build_env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.settings.https_proxy:
            env["HTTPS_PROXY"] = self.settings.https_proxy
            env["https_proxy"] = self.settings.https_proxy
        if self.settings.no_proxy:
            env["NO_PROXY"] = self.settings.no_proxy
            env["no_proxy"] = self.settings.no_proxy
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
    def _parse_stream_line(line: str) -> list[BackendEvent]:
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

        sid = obj.get("session_id") or obj.get("conversation_id") or obj.get("conversationId")
        if sid and isinstance(sid, str):
            events.append(BackendEvent(kind="session_id", session_id=sid, raw=obj))

        if ev_type in ("tool_call", "tool_use"):
            name = str(obj.get("name") or obj.get("tool") or "")
            events.append(BackendEvent(kind="tool_call", tool_name=name, raw=obj))
            return events

        if ev_type == "tool_result":
            name = str(obj.get("name") or obj.get("tool") or "")
            is_err = bool(obj.get("is_error") or obj.get("error"))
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
                        events.append(
                            BackendEvent(
                                kind="tool_call", tool_name=str(block.get("name") or ""), raw=obj
                            )
                        )
                return events

            delta = obj.get("delta") or obj.get("text") or obj.get("content") or ""
            if isinstance(delta, str) and delta:
                events.append(BackendEvent(kind="text_delta", text=delta, raw=obj))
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
        full_prompt = _format_prompt_with_attachments(prompt, attachments)
        cmd = self.build_command(full_prompt, session_id=session_id, tier=tier, mode=mode)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(cwd),
                env=self._build_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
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
        emitted_terminal = False

        try:
            async with asyncio.timeout(self.timeout_sec):
                while True:
                    raw_line = await proc.stdout.readline()
                    if not raw_line:
                        break
                    decoded = raw_line.decode("utf-8", errors="replace")
                    for ev in self._parse_stream_line(decoded):
                        if ev.kind == "text_delta":
                            collected_chunks.append(ev.text)
                        elif ev.kind in ("done", "error"):
                            emitted_terminal = True
                        yield ev
                await proc.wait()
                await stderr_task
        except TimeoutError:
            proc.kill()
            await proc.wait()
            stderr_task.cancel()
            yield BackendEvent(kind="error", text="AI CLI timed out")
            return
        except ValueError as exc:
            proc.kill()
            await proc.wait()
            stderr_task.cancel()
            yield BackendEvent(kind="error", text=f"Stream read overflow: {exc}")
            return

        if proc.returncode != 0 and not emitted_terminal:
            stderr_text = b"".join(stderr_buf).decode("utf-8", errors="replace").strip()
            yield BackendEvent(
                kind="error",
                text=stderr_text or f"CLI exited with code {proc.returncode}",
            )
            return

        if not emitted_terminal:
            yield BackendEvent(kind="done", text="".join(collected_chunks))

    async def health_check(self) -> tuple[bool, str]:
        if self.settings.cli_backend != "agy":
            return True, f"backend={self.settings.cli_backend}"
        try:
            proc = await asyncio.create_subprocess_exec(
                self.settings.agy_bin,
                "login",
                "--status",
                env=self._build_env(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(proc.communicate(), timeout=15.0)
            msg = (out or err).decode("utf-8", errors="replace").strip()
            return proc.returncode == 0, msg or f"exit={proc.returncode}"
        except FileNotFoundError:
            return False, f"{self.settings.agy_bin} binary not found"
        except Exception as exc:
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


def build_backend(settings: GlobalSettings) -> CLIBackend:
    if settings.cli_backend == "opencode":
        return OpenCodeHTTPBackend(settings)
    return SubprocessCLIBackend(settings)
