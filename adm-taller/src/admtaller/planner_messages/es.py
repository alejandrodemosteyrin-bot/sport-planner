"""Spanish (Spain) formatting helpers. No locale dependency: names are spelled out here."""

from __future__ import annotations

from datetime import date, datetime, time

WEEKDAYS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
MONTHS_SHORT = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")


def weekday_name(day: date) -> str:
    return WEEKDAYS[day.weekday()]


def day_header(day: date) -> str:
    """'martes 16 dic'"""
    return f"{weekday_name(day)} {day.day} {MONTHS_SHORT[day.month - 1]}"


def short_date(day: date) -> str:
    """'16 dic'"""
    return f"{day.day} {MONTHS_SHORT[day.month - 1]}"


def relative_day(day: date, today: date) -> str:
    """How a mechanic would say the date: 'hoy', 'mañana', 'el jueves', 'el lunes 15 feb'."""
    delta = (day - today).days
    if delta == 0:
        return "hoy"
    if delta == 1:
        return "mañana"
    if delta == -1:
        return "ayer"
    if 2 <= delta <= 6:
        return f"el {weekday_name(day)}"
    if -6 <= delta <= -2:
        return f"el {weekday_name(day)} pasado"
    if delta > 6:
        return f"el {weekday_name(day)} {short_date(day)}"
    return f"el {short_date(day)}"


def clock(value: datetime | time) -> str:
    """'8:00', '10:30' (no leading zero, as written in Spain)."""
    return f"{value.hour}:{value.minute:02d}"


def duration(minutes: int) -> str:
    """'45 min', '1 h', '2 h 30 min'."""
    minutes = max(0, int(minutes))
    hours, rest = divmod(minutes, 60)
    if hours and rest:
        return f"{hours} h {rest} min"
    if hours:
        return f"{hours} h"
    return f"{rest} min"


def capitalize_first(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text
