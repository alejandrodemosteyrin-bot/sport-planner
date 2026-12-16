"""Working-time calendar for a garage: hours, lunch, weekends, holidays and closures.

All datetimes are timezone-aware in the garage's own IANA zone. Storing the zone (never a
fixed UTC offset) is what makes daylight saving changes come out right.
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

import holidays as holidays_lib

# Spanish autonomous communities and cities, as accepted by the `holidays` package.
SPANISH_REGIONS: dict[str, str] = {
    "AN": "Andalucía",
    "AR": "Aragón",
    "AS": "Asturias",
    "CB": "Cantabria",
    "CE": "Ceuta",
    "CL": "Castilla y León",
    "CM": "Castilla-La Mancha",
    "CN": "Canarias",
    "CT": "Cataluña",
    "EX": "Extremadura",
    "GA": "Galicia",
    "IB": "Illes Balears",
    "MC": "Murcia",
    "MD": "Madrid",
    "ML": "Melilla",
    "NC": "Navarra",
    "PV": "País Vasco",
    "RI": "La Rioja",
    "VC": "Comunitat Valenciana",
}


@dataclass(frozen=True)
class GarageHours:
    timezone: str
    work_days: tuple[int, ...]  # Python weekday numbers, 0 = Monday
    work_start: time
    work_end: time
    lunch_start: time | None = None
    lunch_end: time | None = None
    region: str | None = None

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


@dataclass(frozen=True)
class WorkBlock:
    start: datetime
    end: datetime

    @property
    def minutes(self) -> int:
        return minutes_between(self.start, self.end)


@dataclass(frozen=True)
class DayCalendar:
    day: date
    blocks: tuple[WorkBlock, ...]
    closed_reason: str | None = None  # "weekend" | "holiday: <name>" | "closure: <reason>"

    @property
    def minutes(self) -> int:
        return sum(b.minutes for b in self.blocks)

    @property
    def is_working(self) -> bool:
        return self.minutes > 0


def minutes_between(start: datetime, end: datetime) -> int:
    """Wall-clock minutes between two datetimes in the same zone (never negative)."""
    delta = end.replace(tzinfo=None) - start.replace(tzinfo=None)
    return max(0, int(delta.total_seconds() // 60))


@lru_cache(maxsize=256)
def _holiday_map(region: str | None, year: int) -> dict[date, str]:
    subdiv = region if region in SPANISH_REGIONS else None
    cal = holidays_lib.country_holidays("ES", subdiv=subdiv, years=year, language="es")
    return {d: str(name) for d, name in cal.items()}


def spanish_holiday(region: str | None, day: date) -> str | None:
    """Name of the national or regional public holiday on `day`, if any.

    Data comes from the `holidays` package. Regional calendars are published yearly,
    so the package must be kept up to date; town holidays are not included and are
    told by the mechanic instead (see `Closure`).
    """
    return _holiday_map(region, day.year).get(day)


HolidayLookup = Callable[[str | None, date], str | None]


def day_calendar(
    hours: GarageHours,
    day: date,
    closures: Collection[date] = (),
    holiday_lookup: HolidayLookup = spanish_holiday,
) -> DayCalendar:
    if day in closures:
        return DayCalendar(day, (), "closure")
    if day.weekday() not in hours.work_days:
        return DayCalendar(day, (), "weekend")
    holiday = holiday_lookup(hours.region, day)
    if holiday:
        return DayCalendar(day, (), f"holiday: {holiday}")

    tz = hours.tz
    start = datetime.combine(day, hours.work_start, tzinfo=tz)
    end = datetime.combine(day, hours.work_end, tzinfo=tz)
    if end <= start:
        return DayCalendar(day, (), "no hours")

    blocks: list[WorkBlock] = []
    if hours.lunch_start and hours.lunch_end and hours.lunch_start < hours.lunch_end:
        lunch_start = datetime.combine(day, hours.lunch_start, tzinfo=tz)
        lunch_end = datetime.combine(day, hours.lunch_end, tzinfo=tz)
        if lunch_start > start:
            blocks.append(WorkBlock(start, min(lunch_start, end)))
        if lunch_end < end:
            blocks.append(WorkBlock(max(lunch_end, start), end))
        if not blocks:  # lunch swallows the whole day: treat as closed
            return DayCalendar(day, (), "no hours")
    else:
        blocks.append(WorkBlock(start, end))
    return DayCalendar(day, tuple(blocks))


def clip_from(calendar: DayCalendar, now: datetime, round_to_minutes: int = 5) -> DayCalendar:
    """Drop the part of a day that has already passed (for a plan recomputed mid-day)."""
    if not calendar.blocks:
        return calendar
    local = now.astimezone(calendar.blocks[0].start.tzinfo)
    if round_to_minutes > 1:
        extra = (-local.minute) % round_to_minutes
        if extra or local.second or local.microsecond:
            local = (local + timedelta(minutes=extra)).replace(second=0, microsecond=0)
    blocks = []
    for block in calendar.blocks:
        if block.end <= local:
            continue
        blocks.append(WorkBlock(max(block.start, local), block.end))
    return DayCalendar(calendar.day, tuple(blocks), calendar.closed_reason)


def build_calendars(
    hours: GarageHours,
    first_day: date,
    days: int,
    closures: Collection[date] = (),
    now: datetime | None = None,
    holiday_lookup: HolidayLookup = spanish_holiday,
) -> list[DayCalendar]:
    """Calendars for `days` consecutive dates starting at `first_day`.

    If `now` falls on `first_day`, the hours already gone are removed from that day.
    """
    out: list[DayCalendar] = []
    for offset in range(days):
        day = first_day + timedelta(days=offset)
        cal = day_calendar(hours, day, closures, holiday_lookup)
        if now is not None and now.astimezone(hours.tz).date() == day:
            cal = clip_from(cal, now)
        out.append(cal)
    return out


def next_working_day(
    hours: GarageHours,
    after: date,
    closures: Collection[date] = (),
    holiday_lookup: HolidayLookup = spanish_holiday,
    limit_days: int = 60,
) -> date | None:
    """First working day strictly after `after`."""
    for offset in range(1, limit_days + 1):
        day = after + timedelta(days=offset)
        if day_calendar(hours, day, closures, holiday_lookup).is_working:
            return day
    return None
