"""The scheduling engine: plain, deterministic code. Same inputs, same plan.

Steps (see the plan document, "Scheduling engine"):

1. Filter: closed jobs are not passed in. Jobs waiting on parts are listed separately and
   never given a time block today. Jobs without a time estimate are listed, not scheduled.
2. Score every job (how close the promised date is, in-progress bonus, parts-just-arrived
   bonus, manual priority, age). Earliest promised date first keeps the worst delay small
   when there is more work than hours.
3. Pack jobs into the free blocks of each day in score order.
4. Keep a share of each day unplanned (the buffer).
5. Flag any job whose promised date cannot be met.

The engine knows nothing about the database, WhatsApp or language. Units: minutes.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from admtaller.scheduler.calendar import DayCalendar, WorkBlock, minutes_between

MIN_CHUNK_MINUTES = 30  # the shortest part of a job worth putting in a day
MIN_START_MINUTES = 60  # a job that will not finish today is not started with less than this
MAX_OVERRUN_MINUTES = 15  # a job this close to fitting finishes today, using the buffer
MIN_PIECE_MINUTES = 15  # a job is not started in fewer loose minutes than this before a break
ROUND_MINUTES = 5

RISK_OVERDUE = "overdue"
RISK_WAITING_PARTS = "waiting_parts"
RISK_NOT_ENOUGH_HOURS = "not_enough_hours"


@dataclass(frozen=True)
class Weights:
    """Scoring weights. Stored in the `settings` table so they can be tuned without a deploy.

    Promised dates drive the order (earliest promised first, the rule that keeps the worst
    delay as small as possible). One working day closer is worth `urgency / horizon_days`
    points (20 by default). The two bonuses below add up to less than that, so they only
    reorder cars promised for the same day: a car promised today is never pushed back by a
    car promised tomorrow, whatever state it is in.
    """

    urgency: float = 100.0  # a car promised for the day being planned
    horizon_days: int = 5  # promised dates this many working days away add no urgency
    dated_base: float = 15.0  # any promised date outranks no promised date
    age_max: float = 10.0  # cars without a date are ordered by age, capped here
    age_cap_days: int = 30
    in_progress_bonus: float = 8.0  # finish cars that are already stripped down
    parts_arrived_bonus: float = 5.0
    priority_bonus: float = 10_000.0  # the mechanic's manual priority overrides the score


@dataclass(frozen=True)
class JobInput:
    job_id: int
    remaining_minutes: int | None  # None: the mechanic has not said how long it takes
    promised_date: date | None = None
    in_progress: bool = False
    blocked: bool = False  # at least one needed part has not arrived
    parts_expected: date | None = None  # latest expected arrival among missing parts
    parts_just_arrived: bool = False
    priority: bool = False
    splittable: bool = False
    created_on: date = date.min


@dataclass(frozen=True)
class Slot:
    job_id: int
    start: datetime
    end: datetime
    minutes: int  # working minutes (a slot that crosses lunch is longer on the clock)
    finishes: bool  # False when the job continues on a later day
    # The stretches actually worked: two when the slot crosses the lunch break.
    pieces: tuple[tuple[datetime, datetime], ...] = ()

    @property
    def crosses_break(self) -> bool:
        return len(self.pieces) > 1


@dataclass(frozen=True)
class Risk:
    job_id: int
    reason: str  # RISK_* constant
    promised_date: date
    finish_date: date | None  # simulated finish; None if beyond the horizon
    remaining_minutes: int | None


@dataclass(frozen=True)
class PlanResult:
    day: date
    slots: tuple[Slot, ...]  # today's time blocks, in order
    blocked: tuple[int, ...]  # waiting on parts
    needs_estimate: tuple[int, ...]  # ready, but no usable time estimate
    deferred: tuple[int, ...]  # ready, did not fit today
    at_risk: tuple[Risk, ...]
    capacity_minutes: int  # plannable minutes today, after the buffer
    planned_minutes: int
    finish_dates: dict[int, date] = field(default_factory=dict)
    scores: dict[int, float] = field(default_factory=dict)


def plannable_blocks(calendar: DayCalendar, buffer_pct: int) -> tuple[WorkBlock, ...]:
    """The day's blocks with the unplanned buffer removed from the end of the day."""
    total = calendar.minutes
    if total <= 0:
        return ()
    keep = total * (100 - max(0, min(buffer_pct, 90))) // 100
    keep -= keep % ROUND_MINUTES
    out: list[WorkBlock] = []
    for block in calendar.blocks:
        if keep <= 0:
            break
        take = min(block.minutes, keep)
        out.append(WorkBlock(block.start, block.start + timedelta(minutes=take)))
        keep -= take
    return tuple(out)


class _DayCursor:
    """Hands out consecutive working minutes from a day's blocks."""

    def __init__(self, blocks: Sequence[WorkBlock]) -> None:
        self._segments: list[tuple[datetime, datetime]] = [(b.start, b.end) for b in blocks]

    @property
    def free_minutes(self) -> int:
        return sum(minutes_between(s, e) for s, e in self._segments)

    def sliver(self, need: int) -> int:
        """Loose minutes before a break that a job needing `need` should not start in."""
        if len(self._segments) < 2:
            return 0
        first = minutes_between(*self._segments[0])
        return first if first < MIN_PIECE_MINUTES and need > first else 0

    def drop_first(self) -> None:
        self._segments.pop(0)

    def take(self, minutes: int) -> tuple[tuple[datetime, datetime], ...]:
        """Consume `minutes` (must be <= free_minutes). Returns the stretches worked."""
        assert 0 < minutes <= self.free_minutes
        pieces: list[tuple[datetime, datetime]] = []
        left = minutes
        while left > 0:
            seg_start, seg_end = self._segments[0]
            available = minutes_between(seg_start, seg_end)
            used = min(available, left)
            end = seg_start + timedelta(minutes=used)
            pieces.append((seg_start, end))
            left -= used
            if used == available:
                self._segments.pop(0)
            else:
                self._segments[0] = (end, seg_end)
        return tuple(pieces)


def _overrun_allowance(calendar: DayCalendar, blocks: Sequence[WorkBlock]) -> int:
    """Minutes a last job may run past the planned part of the day, into the buffer."""
    if not blocks:
        return 0
    planned_end = blocks[-1].end
    for block in calendar.blocks:
        if block.start <= planned_end <= block.end:
            return min(MAX_OVERRUN_MINUTES, minutes_between(planned_end, block.end))
    return 0


def _working_days_until(calendars: Sequence[DayCalendar], caps: Sequence[int], due: date) -> int:
    """Working days after the planned day, up to and including `due` (0 = due that day)."""
    return sum(
        1 for cal, cap in zip(calendars[1:], caps[1:], strict=True) if cap > 0 and cal.day <= due
    )


def score_job(
    job: JobInput,
    today: date,
    calendars: Sequence[DayCalendar],
    caps: Sequence[int],
    weights: Weights,
) -> float:
    score = 0.0
    if job.priority:
        score += weights.priority_bonus
    if job.promised_date is not None:
        score += weights.dated_base
        if job.promised_date < today:
            days_late = (today - job.promised_date).days
            score += weights.urgency * 2 + min(days_late, 30)
        else:
            days_away = _working_days_until(calendars, caps, job.promised_date)
            score += weights.urgency * max(0.0, 1 - days_away / max(1, weights.horizon_days))
    else:
        age_days = max(0, (today - job.created_on).days) if job.created_on != date.min else 0
        score += weights.age_max * min(age_days, weights.age_cap_days) / weights.age_cap_days
    if job.in_progress:
        score += weights.in_progress_bonus
    if job.parts_just_arrived:
        score += weights.parts_arrived_bonus
    return round(score, 4)


def build_plan(
    jobs: Sequence[JobInput],
    calendars: Sequence[DayCalendar],
    buffer_pct: int = 15,
    weights: Weights | None = None,
) -> PlanResult:
    """Plan the first day in `calendars`, simulating the following days to spot risk.

    `calendars` must be consecutive days starting with the day being planned; pass enough
    days (a few weeks) for the simulation to place every job.
    """
    if not calendars:
        raise ValueError("at least one calendar day is required")
    weights = weights or Weights()
    today = calendars[0].day
    tomorrow = today + timedelta(days=1)

    day_blocks = [plannable_blocks(cal, buffer_pct) for cal in calendars]
    caps = [sum(b.minutes for b in blocks) for blocks in day_blocks]
    full_day = max(caps, default=0)

    # Blocked jobs are never placed today. For the risk simulation they become
    # available on the expected arrival date, or optimistically the day after today.
    available_from: dict[int, date] = {}
    for job in jobs:
        if job.blocked:
            expected = job.parts_expected or tomorrow
            available_from[job.job_id] = max(expected, tomorrow)
        else:
            available_from[job.job_id] = today

    scores = {job.job_id: score_job(job, today, calendars, caps, weights) for job in jobs}

    def order_key(job: JobInput) -> tuple[float, date, date, int]:
        return (-scores[job.job_id], job.promised_date or date.max, job.created_on, job.job_id)

    simulated = sorted((j for j in jobs if j.remaining_minutes), key=order_key)
    remaining = {j.job_id: int(j.remaining_minutes or 0) for j in simulated}
    by_id = {j.job_id: j for j in jobs}

    today_slots: list[Slot] = []
    finish_dates: dict[int, date] = {}
    started: set[int] = set()  # jobs left half done on an earlier simulated day

    def day_key(job: JobInput) -> tuple[float, date, date, int]:
        # A job left half done counts as in progress: it goes ahead of other cars promised
        # for the same day, but never ahead of a car promised earlier.
        carry = weights.in_progress_bonus if job.job_id in started and not job.in_progress else 0
        return (
            -(scores[job.job_id] + carry),
            job.promised_date or date.max,
            job.created_on,
            job.job_id,
        )

    def place(job: JobInput, cal: DayCalendar, cursor: _DayCursor, overrun_allowed: int) -> None:
        """Give `job` time on this day if the rules allow it."""
        need = remaining[job.job_id]
        sliver = cursor.sliver(need)
        free = cursor.free_minutes - sliver
        if free <= 0:
            return
        overrun = 0
        if need <= free:
            take = need
        elif need - free <= overrun_allowed:
            take, overrun = free, need - free  # finishes today, a little into the buffer
        else:
            # A job may run over into another day if it is marked splittable, is already
            # under way, or is simply longer than any full day.
            under_way = job.in_progress or job.job_id in started
            may_spill = job.splittable or under_way or need > full_day
            smallest = MIN_CHUNK_MINUTES if under_way else MIN_START_MINUTES
            if not may_spill or free < smallest:
                return  # does not fit today: a smaller job fills the gap
            take = free
        if sliver:
            cursor.drop_first()
        pieces = list(cursor.take(take))
        if overrun:
            pieces[-1] = (pieces[-1][0], pieces[-1][1] + timedelta(minutes=overrun))
        remaining[job.job_id] -= take + overrun
        finished = remaining[job.job_id] == 0
        if finished:
            finish_dates[job.job_id] = cal.day
            started.discard(job.job_id)
        else:
            started.add(job.job_id)
        if cal.day == today:
            today_slots.append(
                Slot(
                    job.job_id, pieces[0][0], pieces[-1][1], take + overrun, finished, tuple(pieces)
                )
            )

    for cal, blocks in zip(calendars, day_blocks, strict=True):
        if not blocks:
            continue
        cursor = _DayCursor(blocks)
        overrun_allowed = _overrun_allowance(cal, blocks)
        candidates = sorted(
            (
                j
                for j in simulated
                if remaining[j.job_id] > 0 and available_from[j.job_id] <= cal.day
            ),
            key=day_key,
        )
        # A car due by today that cannot be finished today is late whatever happens. It
        # waits until the other cars due by today that do fit have had their turn, so one
        # late car does not make a second one late.
        late_anyway: list[JobInput] = []
        for job in candidates:
            due_now = job.promised_date is not None and job.promised_date <= cal.day
            if late_anyway and not due_now:
                for late in late_anyway:
                    place(late, cal, cursor, overrun_allowed)
                late_anyway = []
            if cursor.free_minutes <= 0:
                break
            will_not_finish = remaining[job.job_id] > cursor.free_minutes + overrun_allowed
            if due_now and not job.priority and will_not_finish:
                late_anyway.append(job)
                continue
            place(job, cal, cursor, overrun_allowed)
        for late in late_anyway:
            place(late, cal, cursor, overrun_allowed)

    placed_today = {slot.job_id for slot in today_slots}
    blocked = tuple(j.job_id for j in sorted((j for j in jobs if j.blocked), key=order_key))
    needs_estimate = tuple(
        j.job_id
        for j in sorted(
            (j for j in jobs if not j.blocked and not j.remaining_minutes), key=order_key
        )
    )
    deferred = tuple(j.job_id for j in simulated if not j.blocked and j.job_id not in placed_today)

    risks: list[Risk] = []
    for job in jobs:
        if job.promised_date is None:
            continue
        finish = finish_dates.get(job.job_id)
        if job.promised_date < today:
            reason = RISK_OVERDUE
        elif not job.remaining_minutes:
            continue  # no estimate: listed under "needs estimate" instead
        elif finish is None or finish > job.promised_date:
            reason = RISK_WAITING_PARTS if job.blocked else RISK_NOT_ENOUGH_HOURS
        else:
            continue
        risks.append(
            Risk(job.job_id, reason, job.promised_date, finish, by_id[job.job_id].remaining_minutes)
        )
    risks.sort(key=lambda r: (r.promised_date, r.job_id))

    return PlanResult(
        day=today,
        slots=tuple(today_slots),
        blocked=blocked,
        needs_estimate=needs_estimate,
        deferred=deferred,
        at_risk=tuple(risks),
        capacity_minutes=caps[0],
        planned_minutes=sum(s.minutes for s in today_slots),
        finish_dates=finish_dates,
        scores=scores,
    )
