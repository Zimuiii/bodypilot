from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from app.actions import ActionResult
from app.backends import BackendEvent
from app.config import GlobalSettings, TerminalConfig, UserProfile
from app.providers.terminal.dingtalk import DingTalkStreamTerminal
from app.state import StateStore


class _FakeDingTalkAPI:
    def __init__(self) -> None:
        self.sent_texts: list[str] = []
        self.delivered_cards: list[dict[str, Any]] = []
        self.streamed_updates: list[str] = []
        self.updated_cards: list[dict[str, Any]] = []
        self.fail_download = False

    async def send_oto_markdown(self, staff_id: str, title: str, markdown: str) -> None:
        self.sent_texts.append(markdown)

    async def create_and_deliver_card(
        self,
        staff_id: str,
        title: str,
        markdown: str,
        proposal_id: str | None = None,
        streaming: bool = False,
    ) -> str:
        track_id = f"track_{len(self.delivered_cards) + 1}"
        self.delivered_cards.append(
            {
                "staff_id": staff_id,
                "title": title,
                "markdown": markdown,
                "proposal_id": proposal_id,
                "out_track_id": track_id,
            }
        )
        return track_id

    async def stream_card_update(
        self, out_track_id: str, content: str, is_finalize: bool = False
    ) -> None:
        self.streamed_updates.append(content)

    async def update_card_status(self, out_track_id: str, status_banner: str) -> None:
        self.updated_cards.append({"out_track_id": out_track_id, "status": status_banner})

    async def download_robot_media(
        self, download_code: str, dest: Path, max_bytes: int = 10_485_760
    ) -> Path:
        if self.fail_download:
            raise RuntimeError("download timeout")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"fake-image-bytes")
        return dest


class _FakeBackend:
    def __init__(self) -> None:
        self.calls = 0
        self.last_prompt = ""
        self.emit_publish_tool = False

    async def stream_turn(
        self, prompt, cwd, session_id, tier, mode, attachments=None
    ) -> AsyncIterator[BackendEvent]:
        self.calls += 1
        self.last_prompt = prompt
        yield BackendEvent(kind="session_id", session_id="sess_dt_1")
        if self.emit_publish_tool:
            yield BackendEvent(
                kind="tool_result",
                tool_name="zeppbridge/publish_training_plan",
                tool_ok=True,
            )
        yield BackendEvent(kind="text_delta", text="好的，已处理")
        yield BackendEvent(kind="done", text="好的，已处理")


class _FakeActions:
    def __init__(self) -> None:
        self.chat_approved_track: str | None = "track_old_pending"

    async def approve_proposal(self, proposal_id: str, actor_staff_id: str) -> ActionResult:
        return ActionResult(True, "approved", "✅ 已同步手表与手机日历。")

    async def dismiss_proposal(self, proposal_id: str, actor_staff_id: str) -> ActionResult:
        return ActionResult(True, "dismissed", "已忽略本次微调。")

    def mark_latest_approved_from_chat(self, user_id: str) -> str | None:
        t = self.chat_approved_track
        self.chat_approved_track = None
        return t

    def render_schedule_markdown(self, user_id: str) -> str:
        return "### 今日课表\n- 卧推 80kg 5×5"

    def render_profile_markdown(self, user_id: str) -> str:
        return "### 个人档案\n- 身高 178cm"


@pytest.fixture
def terminal_fixture(tmp_path: Path):
    store = StateStore(tmp_path / "coach_ui.db")
    store.init_db()
    u_dir = tmp_path / "users" / "me"
    (u_dir / "memory").mkdir(parents=True)
    (u_dir / "memory" / "athlete_profile.md").write_text(
        "---\ninitialized: false\n---\n", encoding="utf-8"
    )
    profile = UserProfile(
        user_id="me",
        display_name="Me",
        root_dir=u_dir,
        terminal=TerminalConfig(staff_id="staff_001"),
    )
    api = _FakeDingTalkAPI()
    backend = _FakeBackend()
    actions = _FakeActions()
    settings = GlobalSettings(cli_backend="agy")
    term = DingTalkStreamTerminal(
        root_dir=tmp_path,
        settings=settings,
        users={"me": profile},
        store=store,
        backend=backend,
        actions=actions,
        api_client=api,
    )
    return term, backend, api, {"me": profile}


@pytest.mark.asyncio
async def test_unknown_staff_rejected_shortcut_and_onboarding_injected(terminal_fixture):
    term, backend, api, _ = terminal_fixture

    await term.handle_chat_message(staff_id="unknown_99", text="你好", image_download_code=None)
    assert backend.calls == 0
    assert any("未绑定" in m for m in api.sent_texts)

    await term.handle_chat_message(staff_id="staff_001", text="课表", image_download_code=None)
    assert backend.calls == 0
    assert len(api.delivered_cards) == 1
    assert "卧推 80kg" in api.delivered_cards[0]["markdown"]

    await term.handle_chat_message(
        staff_id="staff_001", text="帮我排这周计划", image_download_code=None
    )
    assert backend.calls == 1
    assert "ONBOARDING" in backend.last_prompt


@pytest.mark.asyncio
async def test_image_download_failure_handled_gracefully(terminal_fixture):
    term, backend, api, _ = terminal_fixture
    api.fail_download = True
    await term.handle_chat_message(
        staff_id="staff_001", text="体脂秤截图", image_download_code="bad_code"
    )
    assert backend.calls == 0
    assert any("图片下载失败" in m for m in api.sent_texts)


@pytest.mark.asyncio
async def test_card_button_callback_and_chat_publish_refresh(terminal_fixture):
    term, backend, api, _ = terminal_fixture
    await term.handle_card_callback(
        staff_id="staff_001", action_value="approve:prop_1", out_track_id="track_1"
    )
    assert api.updated_cards[-1]["out_track_id"] == "track_1"
    assert "已同步" in api.updated_cards[-1]["status"]

    backend.emit_publish_tool = True
    await term.handle_chat_message(staff_id="staff_001", text="确认同步", image_download_code=None)
    assert any(c["out_track_id"] == "track_old_pending" for c in api.updated_cards)
