from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from app.backends import BackendEvent
from app.config import UserProfile

logger = logging.getLogger(__name__)

_PROPOSAL_FENCE_START_RE = re.compile(r"```proposal\b")
_TRACE_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl$")
_ARGS_PREVIEW_MAX_LEN = 300
_ERROR_PREVIEW_MAX_LEN = 300


def has_proposal_fence(text: str) -> bool:
    return bool(_PROPOSAL_FENCE_START_RE.search(text))


def compute_skill_sha(root_dir: Path) -> str:
    hasher = hashlib.sha256()
    targets = (
        ("AGENTS.md", root_dir / "AGENTS.md"),
        ("SKILL.md", root_dir / ".agents" / "skills" / "bodypilot-coach" / "SKILL.md"),
    )
    for label, path in targets:
        hasher.update(label.encode("utf-8"))
        hasher.update(b"\x00")
        try:
            if path.is_file():
                hasher.update(path.read_bytes())
        except OSError as exc:
            logger.warning("Failed hashing prompt file %s: %s", path, exc)
        hasher.update(b"\x00")
    return hasher.hexdigest()[:12]


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _pick_int(mapping: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        val = _as_int(mapping.get(key))
        if val is not None:
            return val
    return None


def _find_usage_dict(raw: dict[str, Any]) -> dict[str, Any] | None:
    candidates: list[Any] = [raw.get("usage")]
    for nested_key in ("result", "message", "step_update"):
        nested = raw.get(nested_key)
        if isinstance(nested, dict):
            candidates.append(nested.get("usage"))
    for cand in candidates:
        if isinstance(cand, dict) and cand:
            return cand
    return None


def extract_usage(raw: dict[str, Any] | None) -> dict[str, int] | None:
    if not raw or not isinstance(raw, dict):
        return None
    usage = _find_usage_dict(raw)
    if usage is None:
        return None

    normalized: dict[str, int] = {}
    mappings = (
        ("input_tokens", ("input_tokens", "inputTokens", "prompt_tokens", "inputTokenCount")),
        (
            "cache_read_tokens",
            (
                "cache_read_tokens",
                "cacheReadTokens",
                "cache_read_input_tokens",
                "prompt_cache_hit_tokens",
                "cached_tokens",
                "cachedContentTokenCount",
            ),
        ),
        (
            "cache_creation_tokens",
            ("cache_creation_tokens", "cacheWriteTokens", "cache_creation_input_tokens"),
        ),
        (
            "output_tokens",
            ("output_tokens", "outputTokens", "completion_tokens", "candidatesTokenCount"),
        ),
        ("total_tokens", ("total_tokens", "totalTokens", "totalTokenCount")),
    )
    for dest_key, src_keys in mappings:
        val = _pick_int(usage, *src_keys)
        if val is not None:
            normalized[dest_key] = val
    return normalized or None


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


def _extract_tool_args_preview(
    raw: dict[str, Any] | None, max_len: int = _ARGS_PREVIEW_MAX_LEN
) -> str | None:
    if not raw or not isinstance(raw, dict):
        return None
    params: Any = None
    su = raw.get("step_update")
    if isinstance(su, dict):
        ti = su.get("tool_info")
        if isinstance(ti, dict):
            params = ti.get("parameters") or ti.get("arguments")
    if params is None:
        params = raw.get("parameters") or raw.get("arguments") or raw.get("input")
    if params is None:
        return None
    if isinstance(params, str):
        rendered = params
    else:
        try:
            rendered = json.dumps(params, ensure_ascii=False, separators=(",", ":"))
        except TypeError:
            rendered = str(params)
    return _truncate(rendered, max_len) if rendered else None


def _extract_tool_error(
    raw: dict[str, Any] | None, max_len: int = _ERROR_PREVIEW_MAX_LEN
) -> str | None:
    if not raw or not isinstance(raw, dict):
        return None
    err: Any = None
    su = raw.get("step_update")
    if isinstance(su, dict):
        ti = su.get("tool_info")
        if isinstance(ti, dict):
            err = ti.get("error")
    if err is None:
        err = raw.get("error")
    is_error_result = str(raw.get("status") or "").lower() == "error" or bool(raw.get("is_error"))
    result_text = (
        raw.get("result") if is_error_result and isinstance(raw.get("result"), str) else ""
    )
    if not err:
        text = result_text.strip()
        return _truncate(text, max_len) if text else None
    if isinstance(err, str):
        text = err.strip()
    elif isinstance(err, dict):
        code = str(err.get("code") or "").strip()
        msg = str(err.get("message") or "").strip()
        if code and msg:
            text = f"{code}: {msg}"
        elif code and result_text.strip():
            text = f"{code}: {result_text.strip()}"
        elif msg:
            text = msg
        else:
            text = json.dumps(err, ensure_ascii=False)
    else:
        text = json.dumps(err, ensure_ascii=False)
    return _truncate(text.strip(), max_len) if text.strip() else None


def _extract_call_id(raw: dict[str, Any] | None) -> str | None:
    if not raw or not isinstance(raw, dict):
        return None
    for key in ("callId", "call_id", "toolCallId", "id"):
        val = raw.get(key)
        if isinstance(val, str) and val:
            return val
    return None


class TurnTraceCollector:
    def __init__(self, start_monotonic: float | None = None) -> None:
        self._start = start_monotonic if start_monotonic is not None else time.monotonic()
        self.session_id: str | None = None
        self.tool_steps: list[dict[str, Any]] = []
        self._pending_call_ids: dict[str, int] = {}
        self.usage: dict[str, int] | None = None
        self.error: str | None = None
        self._text_chunks: list[str] = []
        self._final_text: str = ""

    def observe(self, event: BackendEvent) -> None:
        if event.raw is not None:
            parsed_usage = extract_usage(event.raw)
            if parsed_usage is not None:
                self.usage = parsed_usage

        if event.kind == "session_id" and event.session_id:
            self.session_id = event.session_id
        elif event.kind == "tool_call":
            step_idx = len(self.tool_steps)
            self.tool_steps.append(
                {
                    "tool": event.tool_name or "",
                    "ok": None,
                    "args_preview": _extract_tool_args_preview(event.raw),
                    "error": None,
                }
            )
            call_id = _extract_call_id(event.raw)
            if call_id is not None:
                self._pending_call_ids[call_id] = step_idx
        elif event.kind == "tool_result":
            tool_name = event.tool_name or ""
            args_preview = _extract_tool_args_preview(event.raw)
            err_text = _extract_tool_error(event.raw)
            call_id = _extract_call_id(event.raw)
            if call_id is not None and call_id in self._pending_call_ids:
                idx = self._pending_call_ids.pop(call_id)
                step = self.tool_steps[idx]
                step["ok"] = event.tool_ok
                if step["args_preview"] is None and args_preview is not None:
                    step["args_preview"] = args_preview
                step["error"] = err_text
                return
            for step in reversed(self.tool_steps):
                if step["tool"] == tool_name and step["ok"] is None:
                    step["ok"] = event.tool_ok
                    if step["args_preview"] is None and args_preview is not None:
                        step["args_preview"] = args_preview
                    step["error"] = err_text
                    return
            self.tool_steps.append(
                {
                    "tool": tool_name,
                    "ok": event.tool_ok,
                    "args_preview": args_preview,
                    "error": err_text,
                }
            )
        elif event.kind == "text_delta" and event.text:
            self._text_chunks.append(event.text)
        elif event.kind == "done":
            if event.text:
                self._final_text = event.text
        elif event.kind == "error":
            self.error = event.text or "unknown error"

    def duration_ms(self) -> int:
        return max(0, int((time.monotonic() - self._start) * 1000))

    def resolved_response(self) -> str:
        return self._final_text or "".join(self._text_chunks)


class TraceRecorder:
    def __init__(
        self,
        root_dir: Path,
        enabled: bool = True,
        retention_days: int = 30,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.root_dir = root_dir
        self.enabled = enabled
        self.retention_days = retention_days
        self.clock = clock

    def _append_record(self, profile: UserProfile, record: dict[str, Any]) -> bool:
        if not self.enabled:
            return False
        now_dt = datetime.fromtimestamp(self.clock(), tz=ZoneInfo(profile.timezone))
        record.setdefault("ts", now_dt.isoformat(timespec="seconds"))
        trace_path = profile.traces_dir / f"{now_dt.strftime('%Y-%m-%d')}.jsonl"
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            trace_path.parent.mkdir(parents=True, exist_ok=True)
            with trace_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
            return True
        except OSError as exc:
            logger.warning("[%s] Failed writing trace to %s: %s", profile.user_id, trace_path, exc)
            return False

    def record_turn(
        self,
        profile: UserProfile,
        *,
        trigger: Literal["morning", "workout", "chat"],
        mode: Literal["interactive", "proposal_only"],
        tier: Literal["fast", "smart"],
        backend: str,
        model: str,
        prompt: str,
        collector: TurnTraceCollector,
        session_id: str | None = None,
        attachments: list[Path] | None = None,
        proposal_id: str | None = None,
        proposal_parsed: bool | None = None,
        error: str | None = None,
    ) -> str | None:
        if not self.enabled:
            return None
        trace_id = f"tr_{uuid.uuid4().hex[:12]}"
        record: dict[str, Any] = {
            "event_type": "turn",
            "trace_id": trace_id,
            "user_id": profile.user_id,
            "trigger": trigger,
            "mode": mode,
            "tier": tier,
            "backend": backend,
            "model": model,
            "session_id": session_id if session_id is not None else collector.session_id,
            "skill_sha": compute_skill_sha(self.root_dir),
            "duration_ms": collector.duration_ms(),
            "prompt": prompt,
            "attachments": [p.name for p in (attachments or [])],
            "tool_steps": collector.tool_steps,
            "response": collector.resolved_response(),
            "proposal_id": proposal_id,
            "proposal_parsed": proposal_parsed,
            "usage": collector.usage,
            "error": error if error is not None else collector.error,
        }
        return trace_id if self._append_record(profile, record) else None

    def record_proposal_outcome(
        self,
        profile: UserProfile,
        *,
        proposal_id: str,
        status: Literal["approved", "dismissed", "partial_failed"],
        source: Literal["card", "chat"],
        detail: str = "",
    ) -> bool:
        if not self.enabled:
            return False
        record: dict[str, Any] = {
            "event_type": "proposal_outcome",
            "user_id": profile.user_id,
            "proposal_id": proposal_id,
            "status": status,
            "source": source,
            "detail": detail,
        }
        return self._append_record(profile, record)

    def cleanup_expired_traces(
        self,
        traces_dir: Path,
        now_ts: float | None = None,
        tz_name: str = "Asia/Shanghai",
    ) -> int:
        if self.retention_days <= 0:
            return 0
        ts = now_ts if now_ts is not None else self.clock()
        today_date = datetime.fromtimestamp(ts, tz=ZoneInfo(tz_name)).date()
        removed = 0
        try:
            if traces_dir.is_symlink() or not traces_dir.is_dir():
                return 0
            entries = list(traces_dir.iterdir())
        except OSError as exc:
            logger.warning("Failed listing traces dir %s: %s", traces_dir, exc)
            return 0
        for entry in entries:
            match = _TRACE_FILE_RE.match(entry.name)
            if not match:
                continue
            try:
                file_date = date.fromisoformat(match.group(1))
            except ValueError:
                continue
            if (today_date - file_date).days <= self.retention_days:
                continue
            try:
                if entry.is_symlink() or not entry.is_file():
                    continue
                entry.unlink()
                removed += 1
            except FileNotFoundError:
                continue
            except OSError as exc:
                logger.warning("Failed removing expired trace %s: %s", entry, exc)
        return removed
