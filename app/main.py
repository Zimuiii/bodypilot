from __future__ import annotations

import asyncio
import logging
import os
import signal
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from app.actions import ActionExecutor
from app.backends import CLIBackend, build_backend
from app.config import GlobalSettings, UserProfile, load_settings, load_users
from app.providers.scale.base import ScaleProvider
from app.providers.scale.zepp_and_manual import ZeppAndManualScaleProvider
from app.providers.terminal.calendar import CalDAVCalendarClient
from app.providers.terminal.dingtalk import DingTalkAPIClient, DingTalkStreamTerminal
from app.providers.watch.base import WatchProvider
from app.providers.watch.zepp import ZeppWatchProvider
from app.state import StateStore
from app.traces import TraceRecorder
from app.watcher import SyncWatcher

logger = logging.getLogger(__name__)


def build_watch_provider(
    profile: UserProfile, settings: GlobalSettings
) -> tuple[WatchProvider, Path | None]:
    if profile.watch.kind == "zepp":
        watch_provider = ZeppWatchProvider(
            data_dir=profile.watch_data_dir,
            cli_bin=settings.zeppbridge_cli_bin,
            mcp_bin=settings.zeppbridge_mcp_bin,
            tz_name=profile.timezone,
        )
        return watch_provider, watch_provider.db_path
    raise NotImplementedError(f"Watch provider '{profile.watch.kind}' is Phase 2")


def build_scale_provider(profile: UserProfile, zepp_db: Path | None) -> ScaleProvider:
    if profile.scale.kind == "zepp_and_manual":
        return ZeppAndManualScaleProvider(
            csv_path=profile.body_metrics_path,
            zepp_db_path=zepp_db,
        )
    raise NotImplementedError(f"Scale provider '{profile.scale.kind}' is Phase 2")


class CoachRuntime:
    def __init__(
        self,
        root_dir: Path,
        settings: GlobalSettings,
        users: dict[str, UserProfile],
        store: StateStore,
        backend: CLIBackend,
        terminal: DingTalkStreamTerminal,
        watcher: SyncWatcher,
        api_client: DingTalkAPIClient | None = None,
    ) -> None:
        self.root_dir = root_dir
        self.settings = settings
        self.users = users
        self.store = store
        self.backend = backend
        self.terminal = terminal
        self.watcher = watcher
        self.api_client = api_client

    @classmethod
    def from_root(cls, root_dir: Path) -> CoachRuntime:
        settings = load_settings(root_dir / ".env")
        users = load_users(root_dir)
        store = StateStore(root_dir / "state" / "bodypilot.db")
        store.init_db()
        recovered = store.recover_stuck_publishing()
        if recovered:
            logger.warning("Recovered %d interrupted publishing proposal(s) on startup", recovered)

        watches: dict[str, WatchProvider] = {}
        scales: dict[str, ScaleProvider] = {}
        calendars: dict[str, CalDAVCalendarClient] = {}
        user_locks: dict[str, asyncio.Lock] = {}

        for uid, profile in users.items():
            user_locks[uid] = asyncio.Lock()
            watch_provider, zepp_db = build_watch_provider(profile, settings)
            watches[uid] = watch_provider
            scales[uid] = build_scale_provider(profile, zepp_db)
            calendars[uid] = CalDAVCalendarClient(
                url=profile.terminal.caldav_url,
                username=profile.terminal.caldav_username,
                password=profile.terminal.caldav_password,
                calendar_name=profile.terminal.calendar_name,
                tz_name=profile.timezone,
            )

        backend = build_backend(settings, root_dir=root_dir)
        trace_recorder = TraceRecorder(
            root_dir=root_dir,
            enabled=settings.trace_enabled,
            retention_days=settings.trace_retention_days,
        )
        actions = ActionExecutor(
            store=store,
            users=users,
            watches=watches,
            calendars=calendars,
            scales=scales,
            user_locks=user_locks,
            trace_recorder=trace_recorder,
        )
        api_client = DingTalkAPIClient(
            client_id=settings.dingtalk_client_id,
            client_secret=settings.dingtalk_client_secret,
            robot_code=settings.dingtalk_robot_code,
            ai_card_template_id=settings.dingtalk_ai_card_template_id,
            proposal_card_template_id=settings.dingtalk_proposal_card_template_id,
        )
        terminal = DingTalkStreamTerminal(
            root_dir=root_dir,
            settings=settings,
            users=users,
            store=store,
            backend=backend,
            actions=actions,
            api_client=api_client,
            user_locks=user_locks,
            trace_recorder=trace_recorder,
        )
        watcher = SyncWatcher(
            root_dir=root_dir,
            settings=settings,
            users=users,
            store=store,
            watches=watches,
            scales=scales,
            backend=backend,
            terminal=terminal,
            user_locks=user_locks,
            trace_recorder=trace_recorder,
        )
        return cls(
            root_dir,
            settings,
            users,
            store,
            backend,
            terminal,
            watcher,
            api_client=api_client,
        )

    async def startup_checks(self) -> tuple[bool, str]:
        ok, detail = await self.backend.health_check()
        if not ok:
            logger.warning("AI CLI backend health check failed: %s", detail)
            if self.settings.cli_backend == "dsh":
                hint = (
                    "请检查 `.env` 中的 `DEEPSEEK_API_KEY`"
                    "（或 `BODYPILOT_DSH_USE_ACCOUNT` 账号态）、"
                    "`deploy/dsh_mcp.patch.yml` 以及 `dsh --version`。"
                )
            elif self.settings.cli_backend == "agy":
                hint = "请 SSH 执行 `agy login --no-browser` 检查登录态。"
            else:
                hint = f"请检查 `{self.settings.cli_backend}` 服务与凭据配置。"
            for uid in self.users:
                try:
                    await self.terminal.send_alert(
                        uid,
                        "⚠️ AI CLI 状态异常",
                        f"启动自检发现 `{self.settings.cli_backend}` 异常：{detail}。{hint}",
                    )
                except Exception as exc:
                    logger.error("Failed sending startup alert to %s: %s", uid, exc)
        return ok, detail

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        await self.startup_checks()
        scheduler = AsyncIOScheduler()
        scheduler.add_job(
            self.watcher.run_all_users,
            trigger="interval",
            minutes=self.settings.sync_interval_minutes,
            id="bodypilot_sync_watcher",
            coalesce=True,
            max_instances=1,
        )
        scheduler.start()
        client = self.terminal.build_stream_client()

        stop_event = stop_event or asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

        logger.info(
            "BodyPilot started (backend=%s, users=%s)",
            self.settings.cli_backend,
            list(self.users),
        )
        # DingTalkStreamClient.start() catches CancelledError internally and sleeps 10s;
        # race it against stop_event so SIGTERM/SIGINT shuts down promptly.
        stream_task = asyncio.create_task(client.start())
        stop_task = asyncio.create_task(stop_event.wait())
        try:
            done, _ = await asyncio.wait(
                {stream_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if stream_task in done and not stream_task.cancelled():
                exc = stream_task.exception()
                if exc is not None:
                    raise exc
        finally:
            logger.info("Shutting down scheduler, background tasks, and HTTP clients...")
            scheduler.shutdown(wait=False)
            await self.terminal.drain_background_tasks(timeout=15.0)
            if self.api_client is not None:
                await self.api_client.aclose()
            stop_task.cancel()
            stream_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    root = Path(os.environ.get("APP_ROOT") or Path.cwd()).resolve()
    runtime = CoachRuntime.from_root(root)
    asyncio.run(runtime.run_forever())


if __name__ == "__main__":
    main()
