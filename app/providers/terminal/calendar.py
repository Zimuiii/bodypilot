from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import caldav
from icalendar import Alarm, Calendar, Event

_MARKER_TOKEN_RE = re.compile(r"^(?:BP|ZC)-PLAN:[A-Za-z0-9][A-Za-z0-9._:-]*$")
MARKER_RE = re.compile(r"\[(?:BP|ZC)-PLAN:[A-Za-z0-9][A-Za-z0-9._:-]*\]")


def normalize_plan_marker(marker: str) -> str:
    cleaned = marker.strip()
    if not cleaned:
        raise ValueError("Plan marker must not be empty")
    inner = cleaned[1:-1] if (cleaned.startswith("[") and cleaned.endswith("]")) else cleaned
    if not _MARKER_TOKEN_RE.fullmatch(inner):
        raise ValueError(f"Invalid plan marker {marker!r}; expected '[BP-PLAN:YYYY-MM-DD-N]'")
    return f"[{inner}]"


def clamp_summary(summary: str, max_chars: int = 28) -> str:
    cleaned = " ".join(summary.strip().split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 1].rstrip() + "…"


@dataclass
class CalendarEventSpec:
    marker: str
    summary: str
    description: str
    start: datetime
    end: datetime
    alarm_minutes_before: int = 30

    def __post_init__(self) -> None:
        if self.marker.strip():
            self.marker = normalize_plan_marker(self.marker)
        else:
            self.marker = ""


@dataclass
class CalendarChange:
    op: Literal["upsert", "delete"]
    marker: str
    event: CalendarEventSpec | None = None

    def __post_init__(self) -> None:
        self.marker = normalize_plan_marker(self.marker)
        if self.op == "upsert":
            if self.event is None:
                raise ValueError("CalendarChange(op='upsert') requires an event")
            if not self.event.marker:
                self.event.marker = self.marker
            elif self.event.marker != self.marker:
                raise ValueError(
                    f"CalendarChange marker {self.marker!r} does not match "
                    f"event.marker {self.event.marker!r}"
                )


class CalDAVCalendarClient:
    def __init__(
        self,
        url: str,
        username: str,
        password: str,
        calendar_name: str = "训练计划",
        dav_client_factory: Callable[..., Any] | None = None,
        tz_name: str = "Asia/Shanghai",
    ) -> None:
        self.url = url
        self.username = username
        self.password = password
        self.calendar_name = calendar_name
        self._dav_client_factory = dav_client_factory or caldav.DAVClient
        self.tz_name = tz_name

    @contextmanager
    def _open_calendar(self) -> Iterator[Any]:
        client = self._dav_client_factory(
            url=self.url, username=self.username, password=self.password
        )
        has_cm = hasattr(client, "__enter__") and hasattr(client, "__exit__")
        if has_cm:
            client.__enter__()
        try:
            principal = client.principal()
            calendars = principal.calendars()
            if not calendars:
                raise RuntimeError(f"No CalDAV calendars found at {self.url}")
            target = None
            for cal in calendars:
                cal_name = (
                    cal.get_display_name()
                    if hasattr(cal, "get_display_name")
                    else getattr(cal, "name", "")
                )
                if cal_name == self.calendar_name:
                    target = cal
                    break
            if target is None:
                raise RuntimeError(
                    f"CalDAV calendar '{self.calendar_name}' not found at {self.url}"
                )
            yield target
        finally:
            if has_cm:
                client.__exit__(None, None, None)

    @staticmethod
    def _extract_marker_from_raw(raw_ical: str) -> str | None:
        try:
            parsed = Calendar.from_ical(raw_ical)
            for comp in parsed.walk("VEVENT"):
                desc = str(comp.get("description", ""))
                m = MARKER_RE.search(desc)
                if m:
                    return m.group(0)
        except Exception:
            m = MARKER_RE.search(raw_ical)
            if m:
                return m.group(0)
        return None

    def _to_utc(self, dt: datetime) -> datetime:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(self.tz_name))
        return dt.astimezone(UTC)

    def _build_ical(self, spec: CalendarEventSpec) -> str:
        cal = Calendar()
        cal.add("prodid", "-//BodyPilot//CalDAV//CN")
        cal.add("version", "2.0")

        ev = Event()
        ev.add("uid", f"bodypilot-{uuid.uuid4().hex}@local")
        ev.add("dtstamp", datetime.now(UTC))
        # Always serialize in UTC ("...Z") so strict RFC 5545 servers never reject fixed offsets
        ev.add("dtstart", self._to_utc(spec.start))
        ev.add("dtend", self._to_utc(spec.end))
        ev.add("summary", clamp_summary(spec.summary, max_chars=28))

        desc_body = spec.description.strip()
        if not desc_body.startswith(spec.marker):
            desc_body = f"{spec.marker}\n{desc_body}" if desc_body else spec.marker
        ev.add("description", desc_body)

        if spec.alarm_minutes_before > 0:
            alarm = Alarm()
            alarm.add("action", "DISPLAY")
            alarm.add("description", clamp_summary(spec.summary, max_chars=28))
            alarm.add("trigger", timedelta(minutes=-spec.alarm_minutes_before))
            ev.add_component(alarm)

        cal.add_component(ev)
        return cal.to_ical().decode("utf-8")

    def _index_by_marker(self, cal: Any) -> dict[str, list[Any]]:
        index: dict[str, list[Any]] = {}
        for ev in list(cal.events()):
            raw = ev.data if isinstance(ev.data, str) else ev.data.decode("utf-8", errors="ignore")
            marker = self._extract_marker_from_raw(raw)
            if marker:
                index.setdefault(marker, []).append(ev)
        return index

    def upsert_event(self, spec: CalendarEventSpec) -> str:
        marker = normalize_plan_marker(spec.marker)
        spec.marker = marker
        with self._open_calendar() as cal:
            existing = self._index_by_marker(cal).get(marker, [])
            # Save replacement FIRST so a transient server error never wipes the old workout
            ical_str = self._build_ical(spec)
            cal.save_event(ical_str)
            for old_ev in existing:
                old_ev.delete()
            return marker

    def delete_by_marker(self, marker: str) -> int:
        canonical = normalize_plan_marker(marker)
        with self._open_calendar() as cal:
            matches = self._index_by_marker(cal).get(canonical, [])
            for ev in matches:
                ev.delete()
            return len(matches)

    def apply_changes(self, changes: list[CalendarChange]) -> dict[str, int]:
        if not changes:
            return {"upserted": 0, "deleted": 0}
        with self._open_calendar() as cal:
            index = self._index_by_marker(cal)
            upserted = 0
            deleted = 0
            for ch in changes:
                old_matches = index.pop(ch.marker, [])
                if ch.op == "delete":
                    for ev in old_matches:
                        ev.delete()
                        deleted += 1
                elif ch.op == "upsert" and ch.event is not None:
                    new_ev = cal.save_event(self._build_ical(ch.event))
                    upserted += 1
                    for ev in old_matches:
                        ev.delete()
                    index[ch.marker] = [new_ev]
            return {"upserted": upserted, "deleted": deleted}

    def list_upcoming(self, days: int = 7) -> list[CalendarEventSpec]:
        with self._open_calendar() as cal:
            now = datetime.now(UTC)
            start_q = now - timedelta(hours=12)
            end_q = now + timedelta(days=days)
            if hasattr(cal, "search"):
                raw_events = cal.search(start=start_q, end=end_q, event=True, expand=True)
            else:
                raw_events = cal.date_search(start=start_q, end=end_q, expand=True)
            tz = ZoneInfo(self.tz_name)
            specs: list[CalendarEventSpec] = []
            for ev in raw_events:
                raw = (
                    ev.data
                    if isinstance(ev.data, str)
                    else ev.data.decode("utf-8", errors="ignore")
                )
                try:
                    parsed = Calendar.from_ical(raw)
                except Exception:
                    continue
                for comp in parsed.walk("VEVENT"):
                    desc = str(comp.get("description", ""))
                    m = MARKER_RE.search(desc)
                    marker = m.group(0) if m else ""
                    summary = str(comp.get("summary", ""))
                    dtstart = comp.get("dtstart")
                    dtend = comp.get("dtend")
                    start_val = dtstart.dt if dtstart else now
                    end_val = dtend.dt if dtend else start_val
                    if not isinstance(start_val, datetime):
                        start_val = datetime(
                            start_val.year, start_val.month, start_val.day, tzinfo=tz
                        )
                    elif start_val.tzinfo is None:
                        start_val = start_val.replace(tzinfo=tz)
                    if not isinstance(end_val, datetime):
                        end_val = datetime(end_val.year, end_val.month, end_val.day, tzinfo=tz)
                    elif end_val.tzinfo is None:
                        end_val = end_val.replace(tzinfo=tz)
                    specs.append(
                        CalendarEventSpec(
                            marker=marker,
                            summary=summary,
                            description=desc,
                            start=start_val,
                            end=end_val,
                        )
                    )
            specs.sort(key=lambda s: s.start.astimezone(UTC))
            return specs
