from __future__ import annotations

from typing import Protocol


class TerminalProvider(Protocol):
    async def send_proactive_card(
        self,
        user_id: str,
        title: str,
        markdown: str,
        proposal_id: str | None = None,
    ) -> str | None: ...

    async def send_alert(self, user_id: str, title: str, markdown: str) -> None: ...

    async def update_card_status(self, out_track_id: str, status_banner: str) -> None: ...
