from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Protocol

import dingtalk_stream
import httpx

from app.actions import ActionExecutor, cleanup_expired_uploads, read_athlete_frontmatter
from app.backends import (
    CLIBackend,
    is_dsh_session_recovery_error,
    resolve_backend_model,
    session_incompatible_with_model,
    should_isolate_vision_turn,
    should_rotate_session,
)
from app.config import GlobalSettings, UserProfile
from app.state import StateStore
from app.traces import TraceRecorder, TurnTraceCollector

logger = logging.getLogger(__name__)

SCHEDULE_SHORTCUTS = {"课表", "今日", "今日课表", "日程"}
PROFILE_SHORTCUTS = {"档案", "体测", "体重", "我的档案"}

_DEDUP_MAX_SIZE = 2048
_DEDUP_TTL_SEC = 3600.0


def _detect_image_extension(header: bytes, content_type: str = "") -> str:
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if header.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if header.startswith(b"GIF87a") or header.startswith(b"GIF89a"):
        return ".gif"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return ".webp"
    ct = content_type.lower()
    if "png" in ct:
        return ".png"
    if "webp" in ct:
        return ".webp"
    if "gif" in ct:
        return ".gif"
    return ".jpg"


class DingTalkAPIProtocol(Protocol):
    async def send_oto_markdown(self, staff_id: str, title: str, markdown: str) -> None: ...

    async def create_and_deliver_card(
        self,
        staff_id: str,
        title: str,
        markdown: str,
        proposal_id: str | None = None,
        streaming: bool = False,
    ) -> str: ...

    async def stream_card_update(
        self,
        out_track_id: str,
        content: str,
        is_finalize: bool = False,
        is_error: bool = False,
    ) -> None: ...

    async def update_card_status(
        self, out_track_id: str, status_banner: str, flow_status: str = "3"
    ) -> None: ...

    async def download_robot_media(
        self, download_code: str, dest: Path, max_bytes: int = 10_485_760
    ) -> Path: ...


class DingTalkAPIClient:
    """Thin async client for DingTalk OpenAPI (OAuth token, oTo markdown, AI/interactive cards)."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        robot_code: str,
        ai_card_template_id: str = "",
        proposal_card_template_id: str = "",
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.robot_code = robot_code or client_id
        self.ai_card_template_id = ai_card_template_id
        self.proposal_card_template_id = proposal_card_template_id
        self._http = http_client or httpx.AsyncClient(timeout=30.0)
        self._token: str = ""
        self._token_expires_at: float = 0.0
        self._token_lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _get_token(self) -> str:
        now = time.time()
        if self._token and now < (self._token_expires_at - 120):
            return self._token
        async with self._token_lock:
            now = time.time()
            if self._token and now < (self._token_expires_at - 120):
                return self._token
            resp = await self._http.post(
                "https://api.dingtalk.com/v1.0/oauth2/accessToken",
                json={"appKey": self.client_id, "appSecret": self.client_secret},
            )
            resp.raise_for_status()
            data = resp.json()
            self._token = str(data["accessToken"])
            self._token_expires_at = now + float(data.get("expireIn", 7200))
            return self._token

    async def _headers(self) -> dict[str, str]:
        return {
            "x-acs-dingtalk-access-token": await self._get_token(),
            "Content-Type": "application/json",
        }

    async def send_oto_markdown(self, staff_id: str, title: str, markdown: str) -> None:
        if not staff_id:
            return
        headers = await self._headers()
        payload = {
            "robotCode": self.robot_code,
            "userIds": [staff_id],
            "msgKey": "sampleMarkdown",
            "msgParam": json.dumps({"title": title, "text": markdown}, ensure_ascii=False),
        }
        resp = await self._http.post(
            "https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend",
            headers=headers,
            json=payload,
        )
        resp.raise_for_status()

    async def create_and_deliver_card(
        self,
        staff_id: str,
        title: str,
        markdown: str,
        proposal_id: str | None = None,
        streaming: bool = False,
    ) -> str:
        if not staff_id:
            return ""
        template_id = (
            self.proposal_card_template_id
            if proposal_id and self.proposal_card_template_id
            else self.ai_card_template_id
        )
        if not template_id:
            await self.send_oto_markdown(staff_id, title, markdown)
            return ""

        out_track_id = f"bp-{uuid.uuid4().hex[:16]}"
        headers = await self._headers()
        # DingTalk AICardStatus: "1"=PROCESSING, "3"=FINISHED, "5"=FAILED
        card_param_map: dict[str, str] = {
            "title": title,
            "content": markdown,
            "flowStatus": "1" if streaming else "3",
            "status": "待确认" if proposal_id else ("思考中..." if streaming else "完成"),
        }
        if proposal_id:
            card_param_map["proposalId"] = proposal_id
            card_param_map["approveValue"] = f"approve:{proposal_id}"
            card_param_map["dismissValue"] = f"dismiss:{proposal_id}"
            card_param_map["actionsDisabled"] = "false"

        body: dict[str, Any] = {
            "cardTemplateId": template_id,
            "outTrackId": out_track_id,
            "cardData": {"cardParamMap": card_param_map},
            "callbackType": "STREAM",
            "imRobotOpenSpaceModel": {"supportForward": False},
            "openSpaceId": f"dtv1.card//IM_ROBOT.{staff_id}",
            "imRobotOpenDeliverModel": {"spaceType": "IM_ROBOT"},
        }
        try:
            resp = await self._http.post(
                "https://api.dingtalk.com/v1.0/card/instances/createAndDeliver",
                headers=headers,
                json=body,
            )
            resp.raise_for_status()
            return out_track_id
        except Exception as exc:
            logger.warning("DingTalk card delivery failed, falling back to markdown: %s", exc)
            await self.send_oto_markdown(staff_id, title, markdown)
            return ""

    async def stream_card_update(
        self,
        out_track_id: str,
        content: str,
        is_finalize: bool = False,
        is_error: bool = False,
    ) -> None:
        if not out_track_id:
            return
        headers = await self._headers()
        payload = {
            "outTrackId": out_track_id,
            "guid": uuid.uuid4().hex,
            "key": "content",
            "content": content,
            "isFull": True,
            "isFinalize": is_finalize,
            "isError": is_error,
        }
        resp = await self._http.put(
            "https://api.dingtalk.com/v1.0/card/streaming",
            headers=headers,
            json=payload,
        )
        resp.raise_for_status()
        if is_finalize:
            try:
                await self.update_card_status(
                    out_track_id,
                    status_banner="异常" if is_error else "完成",
                    flow_status="5" if is_error else "3",
                )
            except Exception as exc:
                logger.warning("Finalizing card status failed (%s): %s", out_track_id, exc)

    async def update_card_status(
        self, out_track_id: str, status_banner: str, flow_status: str = "3"
    ) -> None:
        if not out_track_id:
            return
        headers = await self._headers()
        payload = {
            "outTrackId": out_track_id,
            "cardData": {
                "cardParamMap": {
                    "status": status_banner,
                    "flowStatus": flow_status,
                    "actionsDisabled": "true",
                }
            },
        }
        resp = await self._http.put(
            "https://api.dingtalk.com/v1.0/card/instances",
            headers=headers,
            json=payload,
        )
        resp.raise_for_status()

    async def download_robot_media(
        self, download_code: str, dest: Path, max_bytes: int = 10_485_760
    ) -> Path:
        headers = await self._headers()
        resp = await self._http.post(
            "https://api.dingtalk.com/v1.0/robot/messageFiles/download",
            headers=headers,
            json={"downloadCode": download_code, "robotCode": self.robot_code},
        )
        resp.raise_for_status()
        download_url = str(resp.json()["downloadUrl"])

        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp_dest = dest.with_suffix(".part")
        total = 0
        header_bytes = bytearray()
        content_type = ""
        try:
            async with self._http.stream("GET", download_url) as r:
                r.raise_for_status()
                content_type = str(r.headers.get("content-type", ""))
                cl = r.headers.get("content-length")
                if cl and cl.isdigit() and int(cl) > max_bytes:
                    raise ValueError(f"Media exceeds {max_bytes} bytes limit")
                with tmp_dest.open("wb") as f:
                    async for chunk in r.aiter_bytes():
                        if len(header_bytes) < 16:
                            header_bytes.extend(chunk[: 16 - len(header_bytes)])
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError(f"Media exceeds {max_bytes} bytes limit")
                        f.write(chunk)
            ext = _detect_image_extension(bytes(header_bytes), content_type)
            final_dest = dest.with_suffix(ext)
            tmp_dest.replace(final_dest)
            return final_dest
        except Exception:
            tmp_dest.unlink(missing_ok=True)
            raise


class DingTalkStreamTerminal:
    def __init__(
        self,
        root_dir: Path,
        settings: GlobalSettings,
        users: dict[str, UserProfile],
        store: StateStore,
        backend: CLIBackend,
        actions: ActionExecutor,
        api_client: DingTalkAPIProtocol,
        user_locks: dict[str, asyncio.Lock] | None = None,
        trace_recorder: TraceRecorder | None = None,
    ) -> None:
        self.root_dir = root_dir
        self.settings = settings
        self.users = users
        self.store = store
        self.backend = backend
        self.actions = actions
        self.api = api_client
        self.user_locks = (
            user_locks if user_locks is not None else {uid: asyncio.Lock() for uid in users}
        )
        self.trace_recorder = trace_recorder
        self._staff_to_user = {profile.terminal.staff_id: uid for uid, profile in users.items()}
        self._seen_events: OrderedDict[str, float] = OrderedDict()
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def resolve_user_by_staff_id(self, staff_id: str) -> UserProfile | None:
        uid = self._staff_to_user.get(staff_id)
        return self.users.get(uid) if uid else None

    def _mark_seen(self, key: str) -> bool:
        """Returns True if key was already seen within TTL (duplicate)."""
        if not key:
            return False
        now = time.monotonic()
        while self._seen_events:
            oldest_k, oldest_t = next(iter(self._seen_events.items()))
            if (now - oldest_t) > _DEDUP_TTL_SEC or len(self._seen_events) >= _DEDUP_MAX_SIZE:
                self._seen_events.pop(oldest_k)
            else:
                break
        if key in self._seen_events:
            return True
        self._seen_events[key] = now
        return False

    def _spawn_task(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    logger.exception("DingTalk background task failed: %s", exc)

        task.add_done_callback(_done)
        return task

    async def drain_background_tasks(self, timeout: float = 15.0) -> None:
        if not self._bg_tasks:
            return
        try:
            async with asyncio.timeout(timeout):
                await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        except TimeoutError:
            logger.warning("Timed out waiting for %d background tasks", len(self._bg_tasks))

    @staticmethod
    def extract_incoming_content(payload: dict[str, Any]) -> tuple[str, list[str]]:
        """Extract (text, image_download_codes) cleanly across text, audio, picture, richText."""
        msgtype = str(payload.get("msgtype") or "").strip().lower()
        content = payload.get("content") if isinstance(payload.get("content"), dict) else {}

        if msgtype == "audio":
            rec = str(content.get("recognition") or "").strip()
            return rec, []

        if msgtype == "picture":
            code = content.get("pictureDownloadCode") or content.get("downloadCode")
            return "", ([str(code)] if code else [])

        if msgtype == "richtext":
            rt_items = content.get("richText")
            if not isinstance(rt_items, list):
                return "", []
            texts: list[str] = []
            codes: list[str] = []
            seen_codes: set[str] = set()
            for item in rt_items:
                if not isinstance(item, dict):
                    continue
                if item.get("text"):
                    texts.append(str(item["text"]).strip())
                code = item.get("pictureDownloadCode") or item.get("downloadCode")
                if code:
                    code_s = str(code)
                    if code_s not in seen_codes:
                        seen_codes.add(code_s)
                        codes.append(code_s)
            return " ".join(t for t in texts if t), codes

        if msgtype in ("", "text"):
            text_obj = payload.get("text") if isinstance(payload.get("text"), dict) else {}
            text = str(text_obj.get("content") or content.get("text") or "").strip()
            return text, []

        # Ignore non-image media types (file, video, etc.) instead of downloading them as .jpg
        return "", []

    def enqueue_chat_event(self, payload: dict[str, Any]) -> bool:
        msg_id = str(payload.get("msgId") or "").strip()
        if msg_id and self._mark_seen(f"chat:{msg_id}"):
            logger.info("Ignoring duplicate DingTalk chat msgId=%s", msg_id)
            return False
        staff_id = str(payload.get("senderStaffId") or payload.get("senderId") or "").strip()
        if not staff_id:
            logger.warning("Ignoring DingTalk chat event with empty staff_id")
            return False
        text, image_codes = self.extract_incoming_content(payload)
        if not text and not image_codes:
            return False
        self._spawn_task(
            self.handle_chat_message(staff_id=staff_id, text=text, image_download_codes=image_codes)
        )
        return True

    def enqueue_card_callback(self, payload: dict[str, Any]) -> bool:
        staff_id = str(payload.get("userId") or payload.get("senderStaffId") or "").strip()
        out_track_id = str(payload.get("outTrackId") or "").strip()
        raw_val = payload.get("content") or "{}"
        if isinstance(raw_val, str):
            try:
                parsed = json.loads(raw_val)
            except json.JSONDecodeError:
                parsed = {}
        else:
            parsed = raw_val
        params = (
            parsed.get("cardPrivateData", {}).get("params", {}) if isinstance(parsed, dict) else {}
        )
        action_val = str(params.get("action") or params.get("value") or "").strip()
        if not staff_id or not action_val:
            return False
        cb_id = str(payload.get("msgId") or payload.get("requestId") or "")
        dedup_key = f"card:{cb_id}" if cb_id else ""
        if dedup_key and self._mark_seen(dedup_key):
            return False
        self._spawn_task(
            self.handle_card_callback(
                staff_id=staff_id, action_value=action_val, out_track_id=out_track_id
            )
        )
        return True

    async def send_proactive_card(
        self,
        user_id: str,
        title: str,
        markdown: str,
        proposal_id: str | None = None,
    ) -> str | None:
        profile = self.users[user_id]
        track_id = await self.api.create_and_deliver_card(
            staff_id=profile.terminal.staff_id,
            title=title,
            markdown=markdown,
            proposal_id=proposal_id,
            streaming=False,
        )
        return track_id or None

    async def send_alert(self, user_id: str, title: str, markdown: str) -> None:
        profile = self.users[user_id]
        await self.api.send_oto_markdown(profile.terminal.staff_id, title, markdown)

    async def update_card_status(self, out_track_id: str, status_banner: str) -> None:
        await self.api.update_card_status(out_track_id, status_banner)

    def _build_interactive_prompt(
        self, profile: UserProfile, user_text: str, last_report_path: str
    ) -> str:
        fm = read_athlete_frontmatter(profile)
        prefix_lines = [
            f"[USER_CONTEXT] user_id={profile.user_id}; "
            f"profile={profile.athlete_profile_path}; "
            f"body_metrics={profile.body_metrics_path}; "
            f"strength_log={profile.strength_progression_path}",
        ]
        if not fm.get("initialized"):
            prefix_lines.append(
                "[ONBOARDING] 当前用户尚未完成首次建档（initialized: false）。"
                "请先读取手表/体测已有数据核对，再在一轮简短问答中补全身高、体重、目标、每周天数、"
                "器械、伤病与摸底重量，并更新 athlete_profile.md。"
            )
        if last_report_path:
            prefix_lines.append(f"[RECENT_AUTO_REPORT] {last_report_path}")
        prefix_lines.append("")
        prefix_lines.append(user_text)
        return "\n".join(prefix_lines)

    async def _safe_push_reply(
        self,
        staff_id: str,
        out_track_id: str,
        title: str,
        content: str,
        is_finalize: bool,
        is_error: bool = False,
    ) -> bool:
        if out_track_id:
            try:
                await self.api.stream_card_update(
                    out_track_id, content, is_finalize=is_finalize, is_error=is_error
                )
                return True
            except TypeError:
                # Backwards-compat with mock APIs lacking is_error kwarg
                try:
                    await self.api.stream_card_update(
                        out_track_id, content, is_finalize=is_finalize
                    )
                    return True
                except Exception as exc:
                    logger.warning("stream_card_update fallback error: %s", exc)
            except Exception as exc:
                logger.warning("stream_card_update failed (%s): %s", out_track_id, exc)
        if is_finalize:
            await self.api.send_oto_markdown(staff_id, title, content)
        return False

    async def handle_chat_message(
        self,
        staff_id: str,
        text: str,
        image_download_code: str | None = None,
        image_download_codes: list[str] | None = None,
    ) -> None:
        if not staff_id:
            return
        profile = self.resolve_user_by_staff_id(staff_id)
        if profile is None:
            await self.api.send_oto_markdown(
                staff_id,
                "未绑定用户",
                f"你的钉钉成员 ID (`{staff_id}`) 尚未绑定到训练导师档案，"
                "请在服务器 `users/<id>/profile.yaml` 中配置 `staff_id`。",
            )
            return

        codes: list[str] = list(image_download_codes or [])
        if image_download_code and image_download_code not in codes:
            codes.insert(0, image_download_code)

        cleaned = text.strip()
        if not codes:
            if not cleaned:
                return
            if cleaned in SCHEDULE_SHORTCUTS:
                if hasattr(self.actions, "render_schedule_markdown_async"):
                    md = await self.actions.render_schedule_markdown_async(profile.user_id)
                else:
                    md = self.actions.render_schedule_markdown(profile.user_id)
                await self.api.create_and_deliver_card(staff_id, "📅 今日与本周课表", md)
                return
            if cleaned in PROFILE_SHORTCUTS:
                md = self.actions.render_profile_markdown(profile.user_id)
                await self.api.create_and_deliver_card(staff_id, "👤 个人训练档案", md)
                return

        attachments: list[Path] = []
        for idx, code in enumerate(codes):
            fname = f"upload_{int(time.time())}_{idx}_{uuid.uuid4().hex[:6]}.img"
            dest = profile.uploads_dir / fname
            try:
                saved = await self.api.download_robot_media(code, dest)
                attachments.append(saved)
            except Exception as exc:
                for prev in attachments:
                    prev.unlink(missing_ok=True)
                await self.api.send_oto_markdown(
                    staff_id,
                    "图片下载失败",
                    f"图片下载失败（{exc}），请重新发送截图或直接输入体重/体脂数字。",
                )
                return
        if attachments and not cleaned:
            cleaned = "我发了一张体脂秤/体测截图，请识别关键体成分指标并追加到 body_metrics.csv。"

        lock = self.user_locks.setdefault(profile.user_id, asyncio.Lock())
        async with lock:
            now_ts = int(time.time())
            backend_name = self.settings.cli_backend
            isolate_vision = should_isolate_vision_turn(
                self.settings, tier="smart", attachments=attachments or None
            )
            effective_model = resolve_backend_model(
                self.settings, "smart", attachments=attachments or None
            )
            if isolate_vision:
                session_id = None
                turn_count = 0
                rotated_at = now_ts
                sess_has_images = False
            else:
                sess = self.store.get_session(profile.user_id, backend=backend_name)
                rotate = should_rotate_session(
                    sess,
                    now_ts=now_ts,
                    max_turns=self.settings.session_max_turns,
                    tz_name=profile.timezone,
                ) or session_incompatible_with_model(self.settings, sess, tier="smart")
                session_id = None if rotate else (sess.session_id if sess else None)
                turn_count = 0 if rotate else (sess.turn_count if sess else 0)
                rotated_at = now_ts if rotate else (sess.rotated_at if sess else now_ts)
                sess_has_images = False if rotate else (sess.has_images if sess else False)

            wm = self.store.get_watermark(profile.user_id)
            prompt = self._build_interactive_prompt(profile, cleaned, wm.last_report_path)

            out_track_id = await self.api.create_and_deliver_card(
                staff_id=staff_id,
                title="🏋️ BodyPilot 训练导师",
                markdown="正在分析你的训练与恢复数据...",
                streaming=True,
            )

            chunks: list[str] = []
            active_session_id = session_id
            new_session_id = session_id
            published_in_chat = False
            turn_errored = False
            turn_error_text: str | None = None
            finalized = False
            last_stream_push = 0.0
            collector = TurnTraceCollector()

            try:
                try:
                    for attempt in range(2):
                        retry_fresh_session = False
                        saw_output = False
                        async for ev in self.backend.stream_turn(
                            prompt=prompt,
                            cwd=self.root_dir,
                            session_id=active_session_id,
                            tier="smart",
                            mode="interactive",
                            attachments=attachments or None,
                        ):
                            collector.observe(ev)
                            if ev.kind == "session_id" and ev.session_id:
                                new_session_id = ev.session_id
                            elif ev.kind == "tool_call" and ev.tool_name:
                                saw_output = True
                                now_m = time.monotonic()
                                if (
                                    out_track_id
                                    and not chunks
                                    and (now_m - last_stream_push) >= 0.4
                                ):
                                    await self._safe_push_reply(
                                        staff_id,
                                        out_track_id,
                                        "🏋️ BodyPilot 训练导师",
                                        f"正在查询数据（`{ev.tool_name}`）...",
                                        is_finalize=False,
                                    )
                                    last_stream_push = now_m
                            elif ev.kind == "tool_result":
                                saw_output = True
                                if ev.tool_ok and ev.tool_name:
                                    if "publish_training_plan" in ev.tool_name:
                                        published_in_chat = True
                            elif ev.kind == "text_delta" and ev.text:
                                saw_output = True
                                chunks.append(ev.text)
                                now_m = time.monotonic()
                                if out_track_id and (now_m - last_stream_push) >= 0.4:
                                    await self._safe_push_reply(
                                        staff_id,
                                        out_track_id,
                                        "🏋️ BodyPilot 训练导师",
                                        "".join(chunks),
                                        is_finalize=False,
                                    )
                                    last_stream_push = now_m
                            elif ev.kind == "done":
                                final_text = ev.text or "".join(chunks) or "已完成处理。"
                                await self._safe_push_reply(
                                    staff_id,
                                    out_track_id,
                                    "🏋️ BodyPilot 训练导师",
                                    final_text,
                                    is_finalize=True,
                                )
                                finalized = True
                            elif ev.kind == "error":
                                err_text = ev.text or "backend error"
                                if (
                                    backend_name == "dsh"
                                    and active_session_id is not None
                                    and is_dsh_session_recovery_error(err_text)
                                ):
                                    self.store.delete_session(profile.user_id, backend=backend_name)
                                    if attempt == 0 and not saw_output and not finalized:
                                        logger.warning(
                                            "[%s] Resetting stale/incompatible dsh session %s "
                                            "and retrying fresh: %s",
                                            profile.user_id,
                                            active_session_id,
                                            err_text,
                                        )
                                        active_session_id = None
                                        new_session_id = None
                                        turn_count = 0
                                        rotated_at = now_ts
                                        sess_has_images = False
                                        collector = TurnTraceCollector()
                                        retry_fresh_session = True
                                        break
                                turn_errored = True
                                turn_error_text = err_text
                                err_md = f"⚠️ 导师处理遇到异常：{ev.text}"
                                await self._safe_push_reply(
                                    staff_id,
                                    out_track_id,
                                    "⚠️ 异常提示",
                                    err_md,
                                    is_finalize=True,
                                    is_error=True,
                                )
                                finalized = True
                        if not retry_fresh_session:
                            break
                except Exception as exc:
                    turn_errored = True
                    turn_error_text = str(exc)
                    logger.exception(
                        "[%s] Unexpected error during interactive turn", profile.user_id
                    )
                    err_md = f"⚠️ 导师服务暂时异常：{exc}"
                    await self._safe_push_reply(
                        staff_id,
                        out_track_id,
                        "⚠️ 异常提示",
                        err_md,
                        is_finalize=True,
                        is_error=True,
                    )
                    finalized = True

                if not finalized:
                    fallback_text = "".join(chunks) or "已完成处理。"
                    try:
                        await self._safe_push_reply(
                            staff_id,
                            out_track_id,
                            "🏋️ BodyPilot 训练导师",
                            fallback_text,
                            is_finalize=True,
                        )
                    except Exception as exc:
                        if turn_error_text is None:
                            turn_error_text = str(exc)
                        raise
            finally:
                if self.trace_recorder is not None:
                    self.trace_recorder.record_turn(
                        profile,
                        trigger="chat",
                        mode="interactive",
                        tier="smart",
                        backend=backend_name,
                        model=effective_model,
                        prompt=prompt,
                        collector=collector,
                        session_id=new_session_id,
                        attachments=attachments or None,
                        error=turn_error_text,
                    )

            if not isolate_vision and new_session_id and not turn_errored:
                self.store.upsert_session(
                    profile.user_id,
                    new_session_id,
                    turn_count + 1,
                    rotated_at,
                    backend=backend_name,
                    has_images=sess_has_images or bool(attachments),
                )
            if published_in_chat:
                old_track = self.actions.mark_latest_approved_from_chat(profile.user_id)
                if old_track:
                    try:
                        await self.api.update_card_status(old_track, "✅ 已通过对话确认同步")
                    except Exception as exc:
                        logger.warning(
                            "Failed updating superseded chat card %s: %s", old_track, exc
                        )
            if attachments:
                cleanup_expired_uploads(
                    profile.uploads_dir,
                    retention_hours=self.settings.upload_retention_hours,
                )

    async def handle_card_callback(
        self, staff_id: str, action_value: str, out_track_id: str
    ) -> dict[str, Any]:
        if not staff_id or ":" not in action_value:
            return {"ok": False, "message": "无效的卡片动作"}
        verb, prop_id = action_value.split(":", 1)
        if verb == "approve":
            res = await self.actions.approve_proposal(prop_id, actor_staff_id=staff_id)
        elif verb == "dismiss":
            res = await self.actions.dismiss_proposal(prop_id, actor_staff_id=staff_id)
        else:
            return {"ok": False, "message": f"未知操作：{verb}"}

        if out_track_id and res.ok:
            await self.api.update_card_status(out_track_id, res.message)
        elif out_track_id and res.status == "partial_failed":
            try:
                await self.api.update_card_status(out_track_id, f"⚠️ {res.message}")
            except Exception as exc:
                logger.warning("Failed marking partial_failed card %s: %s", out_track_id, exc)
            await self.api.send_oto_markdown(staff_id, "同步部分失败", res.message)
        elif not res.ok:
            await self.api.send_oto_markdown(staff_id, "操作提示", res.message)
        return {"ok": res.ok, "status": res.status, "message": res.message}

    def build_stream_client(self) -> dingtalk_stream.DingTalkStreamClient:
        credential = dingtalk_stream.Credential(
            self.settings.dingtalk_client_id, self.settings.dingtalk_client_secret
        )
        client = dingtalk_stream.DingTalkStreamClient(credential)
        terminal = self

        class _ChatHandler(dingtalk_stream.ChatbotHandler):
            async def process(self, callback: dingtalk_stream.CallbackMessage):
                data = callback.data if isinstance(callback.data, dict) else {}
                terminal.enqueue_chat_event(data)
                return dingtalk_stream.AckMessage.STATUS_OK, "OK"

        class _CardHandler(dingtalk_stream.CallbackHandler):
            async def process(self, callback: dingtalk_stream.CallbackMessage):
                data = callback.data if isinstance(callback.data, dict) else {}
                terminal.enqueue_card_callback(data)
                return dingtalk_stream.AckMessage.STATUS_OK, "OK"

        client.register_callback_handler(dingtalk_stream.ChatbotMessage.TOPIC, _ChatHandler())
        client.register_callback_handler(
            dingtalk_stream.CallbackHandler.TOPIC_CARD_CALLBACK, _CardHandler()
        )
        return client
