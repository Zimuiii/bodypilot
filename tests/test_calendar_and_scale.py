from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from app.providers.scale.base import BodyMetricEntry
from app.providers.scale.zepp_and_manual import ZeppAndManualScaleProvider
from app.providers.terminal.calendar import (
    CalDAVCalendarClient,
    CalendarChange,
    CalendarEventSpec,
    clamp_summary,
)


class _FakeEvent:
    def __init__(self, data: str, store: list[_FakeEvent]) -> None:
        self.data = data
        self._store = store

    def delete(self) -> None:
        if self in self._store:
            self._store.remove(self)


class _FakeCalendar:
    def __init__(self, name: str, initial_ics: list[str]) -> None:
        self.name = name
        self.stored: list[_FakeEvent] = []
        for raw in initial_ics:
            self.stored.append(_FakeEvent(raw, self.stored))

    def events(self) -> list[_FakeEvent]:
        return list(self.stored)

    def date_search(self, start: datetime, end: datetime, expand: bool = True) -> list[_FakeEvent]:
        return list(self.stored)

    def save_event(self, ical: str) -> _FakeEvent:
        ev = _FakeEvent(ical, self.stored)
        self.stored.append(ev)
        return ev


class _FakePrincipal:
    def __init__(self, cal: _FakeCalendar) -> None:
        self._cal = cal

    def calendars(self) -> list[_FakeCalendar]:
        return [self._cal]


class _FakeDAVClient:
    def __init__(self, cal: _FakeCalendar) -> None:
        self._cal = cal

    def principal(self) -> _FakePrincipal:
        return _FakePrincipal(self._cal)


def _make_fake_calendar_with_duplicates(marker: str) -> _FakeCalendar:
    raw = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        f"SUMMARY:旧课表\r\nDESCRIPTION:{marker}\\n旧备注\r\n"
        "DTSTART:20261229T110000Z\r\nDTEND:20261229T120000Z\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    return _FakeCalendar("训练计划", [raw, raw])


def test_clamp_summary_and_valarm_and_dedup():
    long_title = "🏋️胸背力量训练超级长标题超出二十八个汉字需要截断测试文本"
    clamped = clamp_summary(long_title)
    assert len(clamped) <= 28

    fake_cal = _make_fake_calendar_with_duplicates("[ZC-PLAN:2026-12-29-1]")
    client = CalDAVCalendarClient(
        "https://calendar.dingtalk.com",
        "u",
        "p",
        "训练计划",
        dav_client_factory=lambda *a, **kw: _FakeDAVClient(fake_cal),
    )
    spec = CalendarEventSpec(
        marker="[ZC-PLAN:2026-12-29-1]",
        summary="🏋️胸背: 卧推80×5×5 | 划船70×4×8",
        description="热身 40×10\n正式组 80×5×5 RIR2",
        start=datetime(2026, 12, 29, 19, 0, tzinfo=UTC),
        end=datetime(2026, 12, 29, 20, 15, tzinfo=UTC),
    )
    client.upsert_event(spec)
    assert len(fake_cal.stored) == 1
    ical_raw = fake_cal.stored[0].data
    assert "[ZC-PLAN:2026-12-29-1]" in ical_raw
    assert "BEGIN:VALARM" in ical_raw
    assert "-PT30M" in ical_raw

    upcoming = client.list_upcoming(days=7)
    assert len(upcoming) == 1
    assert upcoming[0].marker == "[ZC-PLAN:2026-12-29-1]"

    res = client.apply_changes([CalendarChange(op="delete", marker="[ZC-PLAN:2026-12-29-1]")])
    assert res["deleted"] == 1
    assert len(fake_cal.stored) == 0


def test_scale_csv_dedup_and_zepp_db_sync(tmp_path: Path):
    csv_path = tmp_path / "body_metrics.csv"
    db_path = tmp_path / "zepp.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE body_composition (
            date TEXT, weight_kg REAL, body_fat_pct REAL,
            muscle_kg REAL, visceral_fat REAL, bmr_kcal REAL
        );
        INSERT INTO body_composition VALUES ('2026-12-27', 74.6, 18.8, 34.2, 8.0, 1740);
        """
    )
    conn.commit()
    conn.close()

    scale = ZeppAndManualScaleProvider(csv_path, zepp_db_path=db_path)
    synced = scale.sync_latest()
    assert len(synced) == 1 and synced[0].weight_kg == 74.6
    # Second sync deduplicates
    assert scale.sync_latest() == []

    e1 = BodyMetricEntry(date="2026-12-28", source="manual", weight_kg=74.2, body_fat_pct=18.5)
    assert scale.record_entry(e1) is True
    assert scale.record_entry(e1) is False
    recent = scale.get_recent_entries(5)
    assert len(recent) == 2
    assert recent[-1].weight_kg == 74.2
