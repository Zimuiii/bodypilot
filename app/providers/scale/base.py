from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass
class BodyMetricEntry:
    date: str
    source: str
    weight_kg: float | None = None
    body_fat_pct: float | None = None
    muscle_kg: float | None = None
    visceral_fat: float | None = None
    bmr_kcal: float | None = None


class ScaleProvider(Protocol):
    def sync_latest(self) -> list[BodyMetricEntry]: ...
    def record_entry(self, entry: BodyMetricEntry) -> bool: ...
    def get_recent_entries(self, limit: int = 10) -> list[BodyMetricEntry]: ...
