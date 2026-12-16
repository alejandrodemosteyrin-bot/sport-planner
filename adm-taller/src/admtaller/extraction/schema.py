"""The structured output Claude must return, and its validation.

Why one flat action shape instead of one tool per action: the current Sonnet model
rejects forced tool use, and strict schemas are limited to 16 nullable/union parameters.
A flat shape with a typed `fields` list has no unions and no optional parameters, so it
compiles cheaply and is guaranteed valid by structured outputs. Everything is then
validated again here, in code, before anything touches the database.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Literal, get_args

from pydantic import BaseModel, Field

ActionType = Literal[
    "create_job",
    "update_job",
    "add_part",
    "update_part",
    "log_time",
    "close_job",
    "set_closure",
    "ask_clarification",
    "request_plan",
    "request_review",
    "undo_last",
    "reply",
]

FieldName = Literal[
    # vehicle
    "nickname",
    "make",
    "model",
    "color",
    "plate",
    "owner_name",
    "alias",
    # job
    "description",
    "work_needed",
    "status",
    "estimate_minutes",
    "remaining_minutes",
    "promised_date",
    "priority",
    "splittable",
    # part
    "part_description",
    "part_status",
    "expected_date",
    "supplier_note",
    # log_time
    "minutes",
    # close_job
    "outcome",
    # set_closure / request_plan
    "day",
    "reason",
    "closed",
    # ask_clarification
    "held_summary",
]


class FieldValue(BaseModel):
    name: FieldName
    value: str = Field(description="The value as text. Dates as YYYY-MM-DD, minutes as digits.")


class Action(BaseModel):
    type: ActionType
    job_id: int = Field(description="job_id from the open jobs list; 0 when not applicable.")
    part_id: int = Field(description="part_id from the open jobs list; 0 when not applicable.")
    confidence: float = Field(
        description="0 to 1: how sure you are that job_id is the car the mechanic means "
        "(for create_job: that this really is a new car)."
    )
    fields: list[FieldValue]
    text: str = Field(description="Spanish text for ask_clarification and reply; else empty.")
    candidate_job_ids: list[int] = Field(
        description="For ask_clarification or a low-confidence action: the jobs it could be."
    )


class Extraction(BaseModel):
    actions: list[Action]


# --- validation ---------------------------------------------------------------------------

JOB_STATUSES_SETTABLE = ("pending", "in_progress", "paused", "waiting_parts")
PART_STATUSES = ("needed", "ordered", "arrived", "cancelled")
OUTCOMES = ("done", "delivered", "cancelled")

VEHICLE_FIELDS = ("nickname", "make", "model", "color", "plate", "owner_name", "alias")
JOB_FIELDS = (
    "description",
    "work_needed",
    "status",
    "estimate_minutes",
    "remaining_minutes",
    "promised_date",
    "priority",
    "splittable",
)
PART_FIELDS = ("part_description", "part_status", "expected_date", "supplier_note")

_HELD = ("held_summary",)  # allowed on any car action: used only if the action is held
ALLOWED_FIELDS: dict[str, tuple[str, ...]] = {
    "create_job": VEHICLE_FIELDS + tuple(f for f in JOB_FIELDS if f != "remaining_minutes") + _HELD,
    "update_job": VEHICLE_FIELDS + JOB_FIELDS + _HELD,
    "add_part": PART_FIELDS + _HELD,
    "update_part": PART_FIELDS + _HELD,
    "log_time": ("minutes", "remaining_minutes") + _HELD,
    "close_job": ("outcome",) + _HELD,
    "set_closure": ("day", "reason", "closed"),
    "ask_clarification": ("held_summary",),
    "request_plan": ("day",),
    "request_review": (),
    "undo_last": (),
    "reply": (),
}
REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "create_job": ("nickname",),
    "add_part": ("part_description",),
    "log_time": ("minutes",),
    "close_job": ("outcome",),
    "set_closure": ("day",),
}
NEEDS_JOB = ("update_job", "add_part", "update_part", "log_time", "close_job")

_TEXT_FIELDS = (
    "nickname",
    "make",
    "model",
    "color",
    "owner_name",
    "alias",
    "description",
    "work_needed",
    "part_description",
    "supplier_note",
    "reason",
    "held_summary",
)
_INT_FIELDS = ("estimate_minutes", "remaining_minutes", "minutes")
_DATE_FIELDS = ("promised_date", "expected_date", "day")
_BOOL_FIELDS = ("priority", "splittable", "closed")
_CLEARABLE_DATES = ("promised_date", "expected_date")

MAX_MINUTES = 6000  # 100 hours: anything above is a transcription or model mistake
MAX_TEXT = 500
_TRUE = {"true", "yes", "si", "sí", "1"}
_FALSE = {"false", "no", "0"}
_NONE = {"none", "null", "ninguna", "sin fecha"}
_MODERN_PLATE = re.compile(r"^(\d{4})([BCDFGHJKLMNPRSTVWXYZ]{3})$")


class ActionError(ValueError):
    """The action cannot be applied as given. The message is safe to log."""


@dataclass(frozen=True)
class ParsedAction:
    type: str
    job_id: int | None
    part_id: int | None
    confidence: float
    values: dict[str, Any] = field(default_factory=dict)
    text: str = ""
    candidate_job_ids: tuple[int, ...] = ()
    dropped_fields: tuple[str, ...] = ()


def normalize_plate(raw: str) -> str:
    compact = re.sub(r"[\s\-.]", "", raw.upper())
    modern = _MODERN_PLATE.match(compact)
    if modern:
        return f"{modern.group(1)} {modern.group(2)}"
    return re.sub(r"\s+", " ", raw.upper().strip())


def _parse_value(name: str, raw: str, today: date) -> Any:
    value = raw.strip()
    lowered = value.lower()
    if name in _TEXT_FIELDS:
        if not value:
            raise ActionError(f"{name}: empty")
        return value[:MAX_TEXT]
    if name == "plate":
        if not value:
            raise ActionError("plate: empty")
        return normalize_plate(value)[:20]
    if name in _INT_FIELDS:
        try:
            number = int(float(value))
        except ValueError as exc:
            raise ActionError(f"{name}: not a number ({value!r})") from exc
        if not 1 <= number <= MAX_MINUTES:
            raise ActionError(f"{name}: out of range ({number})")
        return number
    if name in _DATE_FIELDS:
        if name in _CLEARABLE_DATES and lowered in _NONE:
            return None
        try:
            parsed = date.fromisoformat(value)
        except ValueError as exc:
            raise ActionError(f"{name}: not a real date ({value!r})") from exc
        if not today - timedelta(days=60) <= parsed <= today + timedelta(days=366):
            raise ActionError(f"{name}: implausible date ({parsed.isoformat()})")
        return parsed
    if name in _BOOL_FIELDS:
        if lowered in _TRUE:
            return True
        if lowered in _FALSE:
            return False
        raise ActionError(f"{name}: not true/false ({value!r})")
    if name == "status":
        if lowered not in JOB_STATUSES_SETTABLE:
            raise ActionError(f"status: not allowed ({value!r})")
        return lowered
    if name == "part_status":
        if lowered not in PART_STATUSES:
            raise ActionError(f"part_status: not allowed ({value!r})")
        return lowered
    if name == "outcome":
        if lowered not in OUTCOMES:
            raise ActionError(f"outcome: not allowed ({value!r})")
        return lowered
    raise ActionError(f"unknown field {name!r}")


def parse_action(action: Action, today: date) -> ParsedAction:
    """Validate one action. Bad optional fields are dropped; bad required ones raise."""
    kind = action.type
    if kind not in get_args(ActionType):
        raise ActionError(f"unknown action type {kind!r}")
    allowed = ALLOWED_FIELDS[kind]
    required = REQUIRED_FIELDS.get(kind, ())

    values: dict[str, Any] = {}
    dropped: list[str] = []
    for item in action.fields:
        if item.name not in allowed:
            dropped.append(f"{item.name}: not valid for {kind}")
            continue
        try:
            values[item.name] = _parse_value(item.name, item.value, today)
        except ActionError as exc:
            if item.name in required:
                raise
            dropped.append(str(exc))

    missing = [name for name in required if name not in values]
    if missing:
        raise ActionError(f"{kind}: missing {', '.join(missing)}")

    job_id = action.job_id if action.job_id > 0 else None
    part_id = action.part_id if action.part_id > 0 else None
    text = action.text.strip()

    if kind in ("update_job", "update_part") and not (set(values) - set(_HELD)):
        raise ActionError(f"{kind}: nothing to change")
    if kind == "update_part" and part_id is None and "part_description" not in values:
        raise ActionError("update_part: needs part_id or part_description")
    if kind in ("ask_clarification", "reply") and not text:
        raise ActionError(f"{kind}: empty text")

    confidence = action.confidence
    if confidence != confidence:  # NaN
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))

    return ParsedAction(
        type=kind,
        job_id=job_id,
        part_id=part_id,
        confidence=confidence,
        values=values,
        text=text[:1000],
        candidate_job_ids=tuple(i for i in action.candidate_job_ids if i > 0),
        dropped_fields=tuple(dropped),
    )
