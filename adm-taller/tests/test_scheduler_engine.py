"""Scheduling engine: pure-code tests, no database."""

from __future__ import annotations

from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from admtaller.scheduler.calendar import (
    GarageHours,
    build_calendars,
    day_calendar,
    next_working_day,
    spanish_holiday,
)
from admtaller.scheduler.engine import (
    RISK_NOT_ENOUGH_HOURS,
    RISK_OVERDUE,
    RISK_WAITING_PARTS,
    JobInput,
    Weights,
    build_plan,
    plannable_blocks,
)

MADRID = ZoneInfo("Europe/Madrid")
HOURS = GarageHours(
    timezone="Europe/Madrid",
    work_days=(0, 1, 2, 3, 4),
    work_start=time(8, 0),
    work_end=time(18, 0),
    lunch_start=time(13, 0),
    lunch_end=time(15, 0),
    region="AN",
)
MONDAY = date(2027, 2, 8)  # an ordinary Monday, no holiday in Andalucía


def cals(first: date = MONDAY, days: int = 21, now: datetime | None = None, **kw):
    return build_calendars(HOURS, first, days, now=now, **kw)


def hhmm(dt: datetime) -> str:
    return dt.strftime("%H:%M")


# --- calendar ---------------------------------------------------------------------------


def test_working_day_has_two_blocks_around_lunch():
    cal = day_calendar(HOURS, MONDAY)
    assert [(hhmm(b.start), hhmm(b.end)) for b in cal.blocks] == [
        ("08:00", "13:00"),
        ("15:00", "18:00"),
    ]
    assert cal.minutes == 480


def test_weekend_holiday_and_closure_are_closed():
    assert not day_calendar(HOURS, date(2027, 2, 13)).is_working  # Saturday
    # 2027-03-01: "Lunes siguiente a Día de Andalucía" (regional, Andalucía only)
    assert spanish_holiday("AN", date(2027, 3, 1))
    assert not day_calendar(HOURS, date(2027, 3, 1)).is_working
    madrid_hours = GarageHours("Europe/Madrid", (0, 1, 2, 3, 4), time(8), time(18), region="MD")
    assert day_calendar(madrid_hours, date(2027, 3, 1)).is_working
    # National holiday applies everywhere
    assert not day_calendar(madrid_hours, date(2027, 10, 12)).is_working
    # A closure told by the mechanic
    assert not day_calendar(HOURS, MONDAY, closures={MONDAY}).is_working


def test_next_working_day_skips_weekend_and_holiday():
    friday = date(2027, 2, 26)
    # Monday March 1 is a regional holiday in Andalucía, so the next working day is Tuesday.
    assert next_working_day(HOURS, friday) == date(2027, 3, 2)


def test_daylight_saving_days_keep_wall_clock_hours():
    # Clocks change on Sunday 2027-03-28 and Sunday 2027-10-31. Garages open Sundays here.
    sunday_hours = GarageHours("Europe/Madrid", (6,), time(1, 0), time(5, 0))
    spring = day_calendar(sunday_hours, date(2027, 3, 28))
    autumn = day_calendar(sunday_hours, date(2027, 10, 31))
    # The plan works in wall-clock time, so a 01:00-05:00 shift is always shown as 4 hours.
    assert spring.minutes == 240 and autumn.minutes == 240
    # And the Monday after each change starts at 08:00 local, with the right UTC offset.
    after_spring = day_calendar(HOURS, date(2027, 3, 29)).blocks[0].start
    after_autumn = day_calendar(HOURS, date(2027, 11, 2)).blocks[0].start
    assert after_spring.utcoffset().total_seconds() == 7200
    assert after_autumn.utcoffset().total_seconds() == 3600


def test_clip_removes_hours_already_gone():
    now = datetime(2027, 2, 8, 11, 2, tzinfo=MADRID)
    today = cals(now=now)[0]
    assert hhmm(today.blocks[0].start) == "11:05"  # rounded up to 5 minutes
    assert today.minutes == 115 + 180
    late = cals(now=datetime(2027, 2, 8, 19, 0, tzinfo=MADRID))[0]
    assert late.minutes == 0


def test_buffer_is_taken_from_the_end_of_the_day():
    blocks = plannable_blocks(day_calendar(HOURS, MONDAY), 15)
    assert sum(b.minutes for b in blocks) == 405  # 85% of 480, rounded down to 5 minutes
    assert hhmm(blocks[-1].end) == "16:45"
    assert plannable_blocks(day_calendar(HOURS, MONDAY), 0)[-1].end.hour == 18


# --- planning ---------------------------------------------------------------------------


def test_empty_day():
    plan = build_plan([], cals())
    assert plan.slots == () and plan.at_risk == () and plan.capacity_minutes == 405


def test_jobs_are_packed_in_order_and_flow_across_lunch():
    jobs = [
        JobInput(1, 150, promised_date=MONDAY),
        JobInput(2, 180, promised_date=date(2027, 2, 9)),
        JobInput(3, 60),
    ]
    plan = build_plan(jobs, cals())
    assert [s.job_id for s in plan.slots] == [1, 2, 3]
    first, second, third = plan.slots
    assert (hhmm(first.start), hhmm(first.end)) == ("08:00", "10:30")
    # 10:30 + 3 h of work crosses the 13:00-15:00 lunch: ends 15:30
    assert (hhmm(second.start), hhmm(second.end)) == ("10:30", "15:30")
    assert second.crosses_break and second.minutes == 180
    assert (hhmm(third.start), hhmm(third.end)) == ("15:30", "16:30")
    assert plan.planned_minutes == 390


def test_overloaded_day_defers_and_fills_gap_with_smaller_job():
    jobs = [
        JobInput(1, 300, promised_date=MONDAY),
        JobInput(2, 240, promised_date=date(2027, 2, 9)),  # does not fit in what is left
        JobInput(3, 90),  # smaller job fills the gap
    ]
    plan = build_plan(jobs, cals())
    assert [s.job_id for s in plan.slots] == [1, 3]
    assert plan.deferred == (2,)
    assert plan.finish_dates[2] == date(2027, 2, 9)
    assert plan.at_risk == ()


def test_all_jobs_blocked_gives_no_slots():
    jobs = [
        JobInput(1, 120, blocked=True, parts_expected=date(2027, 2, 10)),
        JobInput(2, 60, blocked=True),
    ]
    plan = build_plan(jobs, cals())
    assert plan.slots == ()
    assert set(plan.blocked) == {1, 2}
    assert plan.finish_dates[1] == date(2027, 2, 10)  # simulated from the arrival date


def test_blocked_job_is_never_scheduled_today_even_if_part_is_due_today():
    jobs = [JobInput(1, 60, blocked=True, parts_expected=MONDAY, promised_date=MONDAY)]
    plan = build_plan(jobs, cals())
    assert plan.slots == ()
    assert [(r.job_id, r.reason) for r in plan.at_risk] == [(1, RISK_WAITING_PARTS)]


def test_part_just_arrived_ranks_above_plain_job():
    jobs = [JobInput(1, 120), JobInput(2, 120, parts_just_arrived=True)]
    plan = build_plan(jobs, cals())
    assert [s.job_id for s in plan.slots] == [2, 1]


def test_in_progress_bonus_finishes_started_cars_first():
    jobs = [JobInput(1, 120), JobInput(2, 120, in_progress=True)]
    assert [s.job_id for s in build_plan(jobs, cals()).slots] == [2, 1]


def test_overdue_job_goes_first_and_is_flagged():
    jobs = [
        JobInput(1, 120, promised_date=MONDAY),
        JobInput(2, 120, promised_date=date(2027, 2, 5)),  # last Friday
    ]
    plan = build_plan(jobs, cals())
    assert plan.slots[0].job_id == 2
    assert [(r.job_id, r.reason) for r in plan.at_risk] == [(2, RISK_OVERDUE)]


def test_manual_priority_overrides_everything():
    jobs = [
        JobInput(1, 120, promised_date=date(2027, 2, 5)),  # overdue
        JobInput(2, 120, priority=True),
    ]
    assert build_plan(jobs, cals()).slots[0].job_id == 2


def test_promised_date_outranks_no_date_and_age_orders_the_rest():
    jobs = [
        JobInput(1, 60, created_on=date(2027, 1, 1)),
        JobInput(2, 60, created_on=date(2027, 2, 1)),
        JobInput(3, 60, promised_date=date(2027, 3, 30)),  # far away, but dated
    ]
    assert [s.job_id for s in build_plan(jobs, cals(days=60)).slots] == [3, 1, 2]


def test_not_enough_hours_is_flagged_with_simulated_finish():
    jobs = [
        JobInput(1, 400, promised_date=MONDAY),
        JobInput(2, 300, promised_date=MONDAY),
    ]
    plan = build_plan(jobs, cals())
    flagged = {r.job_id: r for r in plan.at_risk}
    assert list(flagged) == [2]
    assert flagged[2].reason == RISK_NOT_ENOUGH_HOURS
    assert flagged[2].finish_date == date(2027, 2, 9)


def test_job_longer_than_a_day_spans_days():
    jobs = [JobInput(1, 900), JobInput(2, 60, promised_date=MONDAY)]
    plan = build_plan(jobs, cals())
    # The short dated job goes first; the long one uses the rest of the day and carries on.
    assert [(s.job_id, s.minutes, s.finishes) for s in plan.slots] == [
        (2, 60, True),
        (1, 345, False),
    ]
    # Monday 345 + Tuesday 405 + Wednesday 150.
    assert plan.finish_dates[1] == date(2027, 2, 10)


def test_feasible_job_due_today_is_not_pushed_out_by_a_hopeless_one():
    jobs = [
        JobInput(1, 150, promised_date=MONDAY),
        JobInput(2, 900, promised_date=date(2027, 2, 9)),  # cannot make tomorrow anyway
    ]
    plan = build_plan(jobs, cals())
    assert plan.slots[0].job_id == 1 and plan.slots[0].finishes
    assert [(r.job_id, r.reason) for r in plan.at_risk] == [(2, RISK_NOT_ENOUGH_HOURS)]


def test_long_job_alone_starts_today_and_continues():
    plan = build_plan([JobInput(1, 900)], cals())
    assert len(plan.slots) == 1 and not plan.slots[0].finishes
    assert plan.slots[0].minutes == 405
    assert plan.finish_dates[1] == date(2027, 2, 10)


def test_splittable_job_uses_the_rest_of_the_day():
    jobs = [JobInput(1, 300, promised_date=MONDAY), JobInput(2, 240, splittable=True)]
    plan = build_plan(jobs, cals())
    assert [(s.job_id, s.minutes, s.finishes) for s in plan.slots] == [
        (1, 300, True),
        (2, 105, False),
    ]
    assert plan.finish_dates[2] == date(2027, 2, 9)


def test_job_without_estimate_is_listed_not_scheduled():
    jobs = [JobInput(1, None, promised_date=MONDAY), JobInput(2, 60)]
    plan = build_plan(jobs, cals())
    assert plan.needs_estimate == (1,)
    assert [s.job_id for s in plan.slots] == [2]


def test_replan_from_now_only_uses_the_hours_left():
    now = datetime(2027, 2, 8, 15, 30, tzinfo=MADRID)
    jobs = [JobInput(1, 60), JobInput(2, 200)]
    plan = build_plan(jobs, cals(now=now))
    # 15:30-18:00 is 150 minutes, 85% is 125 after rounding.
    assert plan.capacity_minutes == 125
    assert [s.job_id for s in plan.slots] == [1]
    assert hhmm(plan.slots[0].start) == "15:30"


def test_same_inputs_same_plan_and_weights_are_tunable():
    jobs = [JobInput(1, 120, in_progress=True), JobInput(2, 120, parts_just_arrived=True)]
    assert build_plan(jobs, cals()) == build_plan(jobs, cals())
    flipped = Weights(in_progress_bonus=5, parts_arrived_bonus=50)
    assert build_plan(jobs, cals(), weights=flipped).slots[0].job_id == 2


def test_closed_first_day_has_no_capacity():
    saturday = date(2027, 2, 13)
    plan = build_plan([JobInput(1, 60)], cals(first=saturday))
    assert plan.slots == () and plan.capacity_minutes == 0
    assert plan.finish_dates[1] == date(2027, 2, 15)


# --- rules found by replaying a whole week (see docs/simulated-week.md) --------------------

TUESDAY = date(2027, 2, 9)


def test_car_promised_today_is_never_pushed_back_by_one_promised_tomorrow():
    jobs = [
        JobInput(1, 150, promised_date=MONDAY),
        # Promised tomorrow, already stripped down, its parts just in: still second.
        JobInput(2, 240, promised_date=TUESDAY, in_progress=True, parts_just_arrived=True),
    ]
    plan = build_plan(jobs, cals())
    assert [s.job_id for s in plan.slots] == [1, 2]
    assert plan.scores[1] > plan.scores[2]
    weights = Weights()
    assert weights.in_progress_bonus + weights.parts_arrived_bonus < (
        weights.urgency / weights.horizon_days
    )


def test_half_done_job_does_not_jump_ahead_of_an_earlier_promise_the_next_day():
    jobs = [
        JobInput(1, 300, promised_date=MONDAY),
        JobInput(2, 600, promised_date=date(2027, 2, 11)),  # longer than a day: starts today
        JobInput(3, 150, promised_date=TUESDAY),  # does not fit in what is left of Monday
    ]
    plan = build_plan(jobs, cals())
    assert [(s.job_id, s.finishes) for s in plan.slots] == [(1, True), (2, False)]
    assert plan.finish_dates[3] == TUESDAY  # goes first on Tuesday, before the big job
    assert plan.at_risk == ()


def test_big_job_is_not_started_in_the_last_minutes_of_the_day():
    plan = build_plan([JobInput(1, 360, promised_date=MONDAY), JobInput(2, 600)], cals())
    assert [s.job_id for s in plan.slots] == [1]  # 45 minutes left: not worth starting

    under_way = [JobInput(1, 360, promised_date=MONDAY), JobInput(2, 600, in_progress=True)]
    plan = build_plan(under_way, cals())
    assert [(s.job_id, s.minutes) for s in plan.slots] == [(1, 360), (2, 45)]


def test_job_a_few_minutes_too_long_finishes_today_using_the_buffer():
    plan = build_plan([JobInput(1, 300, promised_date=MONDAY), JobInput(2, 115)], cals())
    last = plan.slots[-1]
    assert (last.job_id, last.minutes, last.finishes) == (2, 115, True)
    assert hhmm(last.end) == "16:55"  # planned time ends 16:45; ten minutes of the buffer
    assert plan.finish_dates[2] == MONDAY

    plan = build_plan([JobInput(1, 300, promised_date=MONDAY), JobInput(2, 125)], cals())
    assert [s.job_id for s in plan.slots] == [1]  # twenty minutes over: another day


def test_car_that_will_be_late_anyway_lets_the_ones_that_fit_go_first():
    jobs = [
        JobInput(1, 500, promised_date=MONDAY, parts_just_arrived=True),  # cannot be done today
        JobInput(2, 150, promised_date=MONDAY),
        JobInput(3, 90, promised_date=MONDAY),
    ]
    plan = build_plan(jobs, cals())
    assert [(s.job_id, s.finishes) for s in plan.slots] == [(2, True), (3, True), (1, False)]
    assert [r.job_id for r in plan.at_risk] == [1]

    urgent = [JobInput(1, 500, promised_date=MONDAY, priority=True), JobInput(2, 150, MONDAY)]
    assert build_plan(urgent, cals()).slots[0].job_id == 1  # the mechanic's word comes first


def test_job_does_not_start_in_loose_minutes_before_lunch():
    ten_to_one = datetime(2027, 2, 8, 12, 50, tzinfo=MADRID)
    plan = build_plan([JobInput(1, 120)], cals(now=ten_to_one))
    assert [(hhmm(a), hhmm(b)) for a, b in plan.slots[0].pieces] == [("15:00", "17:00")]

    plan = build_plan([JobInput(1, 10)], cals(now=ten_to_one))
    assert hhmm(plan.slots[0].start) == "12:50"  # a job that fits there still uses it


def test_slot_across_lunch_keeps_both_stretches():
    plan = build_plan([JobInput(1, 150), JobInput(2, 180)], cals())
    second = plan.slots[1]
    assert [(hhmm(a), hhmm(b)) for a, b in second.pieces] == [
        ("10:30", "13:00"),
        ("15:00", "15:30"),
    ]
