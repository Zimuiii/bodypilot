from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol


class SyncStatus(StrEnum):
    OK = "ok"
    LOCKED = "locked"
    AUTH_EXPIRED = "auth_expired"
    ERROR = "error"


@dataclass
class SyncResult:
    status: SyncStatus
    detail: str = ""
    details_remaining: bool = False


@dataclass
class SleepSnapshot:
    date: str
    duration_min: int
    hrv: float | None = None
    readiness: float | None = None
    rhr: float | None = None


@dataclass
class WorkoutRecord:
    workout_id: str
    sport: str
    start_ts: int
    end_ts: int
    duration_min: int
    title: str = ""


@dataclass
class WatchPlanEntry:
    date: str
    sport: str
    name: str
    watch_synced: bool


class WatchProvider(Protocol):
    async def sync_incremental(self) -> SyncResult: ...

    def get_today_sleep(self, today_str: str) -> SleepSnapshot | None: ...

    def get_workouts_after(self, since_end_ts: int) -> list[WorkoutRecord]: ...

    def get_active_plan(
        self, days: int = 7, from_date: str | None = None
    ) -> list[WatchPlanEntry]: ...

    async def publish_training_plan(self) -> dict[str, Any]: ...
