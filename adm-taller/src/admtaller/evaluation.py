"""Evaluation of the model's reading of mechanics' notes.

Each case in `evals/cases.jsonl` is one synthetic note sent to the same invented garage
(`evals/garage.json`), with the result it should have. A case runs through the real
pipeline: context, model call, validation, apply. It is then scored on what ended up in
the records, not on the exact wording of the model's answer.

Three numbers come out:

* car match: the note changed exactly the cars it was about (and asked when it could not
  tell which car was meant);
* fields: the expected values are in the records;
* inventions: a time, date, plate, owner or part appeared that the note did not give.

`--self-check` feeds the expected answers back in instead of calling the model. It proves
the harness and the case file are sound, and needs no API key. It says nothing about the
model.

Everything happens inside a transaction that is rolled back: no data is left behind.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from admtaller import db
from admtaller.config import Settings
from admtaller.extraction.client import ExtractionResult, Extractor, Usage
from admtaller.extraction.prompt import ExtractionContext
from admtaller.extraction.schema import Action
from admtaller.models import (
    Clarification,
    Closure,
    Garage,
    Job,
    JobEvent,
    JobStatus,
    Mechanic,
    Message,
    MessageStatus,
    Part,
    PartStatus,
    Vehicle,
)
from admtaller.whatsapp.client import LogClient
from admtaller.whatsapp.inbound import Inbound, ingest
from admtaller.worker.pipeline import Deps, process_message

CAR_MATCH_TARGET = 0.95
FIELD_TARGET = 0.90
MAX_INVENTIONS = 0

VEHICLE_FIELDS = ("plate", "color", "make", "model", "owner_name")
GUARDED_FIELDS = ("estimate_minutes", "promised_date", "plate", "owner_name")


def _plain(text: object) -> str:
    folded = unicodedata.normalize("NFKD", str(text).lower())
    return "".join(ch for ch in folded if not unicodedata.combining(ch)).strip()


@dataclass(frozen=True)
class Case:
    id: str
    say: str
    expect: tuple[dict[str, Any], ...]


@dataclass
class CaseResult:
    case: Case
    car_ok: bool = True
    fields_ok: int = 0
    fields_total: int = 0
    inventions: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)
    replies: list[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.car_ok and self.fields_ok == self.fields_total and not self.inventions


@dataclass
class Report:
    results: list[CaseResult]
    model: str
    self_check: bool
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0

    @property
    def car_match(self) -> float:
        return sum(r.car_ok for r in self.results) / max(1, len(self.results))

    @property
    def field_accuracy(self) -> float:
        total = sum(r.fields_total for r in self.results)
        return sum(r.fields_ok for r in self.results) / max(1, total)

    @property
    def inventions(self) -> int:
        return sum(len(r.inventions) for r in self.results)

    @property
    def meets_targets(self) -> bool:
        return (
            self.car_match >= CAR_MATCH_TARGET
            and self.field_accuracy >= FIELD_TARGET
            and self.inventions <= MAX_INVENTIONS
        )


def load_cases(folder: Path) -> tuple[dict[str, Any], list[Case]]:
    garage = json.loads((folder / "garage.json").read_text(encoding="utf-8"))
    cases = []
    for line in (folder / "cases.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            raw = json.loads(line)
            cases.append(Case(raw["id"], raw["say"], tuple(raw["expect"])))
    return garage, cases


# --- the garage every case starts from ------------------------------------------------------


def _seed(session: Session, spec: dict[str, Any], index: int, now: datetime) -> Garage:
    garage = Garage(name=f"Taller de prueba {index}", region="AN", plan_price_eur=Decimal("96.00"))
    garage.mechanics.append(Mechanic(name="Manolo", whatsapp_number=f"+346009{index:05d}"))
    session.add(garage)
    session.flush()
    for car in spec["cars"]:
        vehicle = Vehicle(
            garage_id=garage.id,
            nickname=car["nickname"],
            make=car.get("make"),
            model=car.get("model"),
            color=car.get("color"),
            plate=car.get("plate"),
            owner_name=car.get("owner"),
        )
        parts = car.get("parts", [])
        spent = int(car.get("spent", 0))
        blocked = any(p["status"] != PartStatus.ARRIVED for p in parts)
        job = Job(
            garage_id=garage.id,
            vehicle=vehicle,
            work_needed=car.get("work"),
            estimate_minutes=car.get("estimate"),
            time_spent_minutes=spent,
            started=spent > 0,
            promised_date=date.fromisoformat(car["promised"]) if car.get("promised") else None,
            status=(
                JobStatus.WAITING_PARTS
                if blocked
                else JobStatus.IN_PROGRESS
                if spent
                else JobStatus.PENDING
            ),
            created_at=now,
            updated_at=now,
        )
        for part in parts:
            job.parts.append(
                Part(
                    garage_id=garage.id,
                    description=part["description"],
                    status=part["status"],
                    expected_date=(
                        date.fromisoformat(part["expected"]) if part.get("expected") else None
                    ),
                    created_at=now,
                )
            )
        session.add_all([vehicle, job])
    session.flush()
    return garage


def _jobs(session: Session, garage: Garage) -> list[Job]:
    return list(session.scalars(select(Job).where(Job.garage_id == garage.id).order_by(Job.id)))


def _find_part(job: Job, token: str) -> Part | None:
    return next((p for p in job.parts if _plain(token) in _plain(p.description)), None)


# --- self-check: turn the expected result back into actions ---------------------------------


def _action(kind: str, job_id: int = 0, part_id: int = 0, text: str = "", **kw: Any) -> Action:
    candidates = kw.pop("candidates", [])
    return Action.model_validate(
        {
            "type": kind,
            "job_id": job_id,
            "part_id": part_id,
            "confidence": 1.0,
            "fields": [{"name": k, "value": _text(v)} for k, v in kw.items() if v is not None],
            "text": text,
            "candidate_job_ids": candidates,
        }
    )


def _text(value: object) -> str:
    return str(value).lower() if isinstance(value, bool) else str(value)


def _part_fields(expected: dict[str, Any]) -> dict[str, Any]:
    return {
        "part_status": expected.get("part_status"),
        "expected_date": expected.get("expected_date"),
    }


def expected_actions(case: Case, by_name: dict[str, Job]) -> list[Action]:
    actions: list[Action] = []
    for expected in case.expect:
        values = dict(expected.get("set", {}))
        if "car" in expected:
            job = by_name[expected["car"]]
            if "time_spent_minutes" in values:
                actions.append(
                    _action(
                        "log_time",
                        job.id,
                        minutes=values.pop("time_spent_minutes") - job.time_spent_minutes,
                        remaining_minutes=values.pop("remaining_minutes", None),
                    )
                )
            if values:
                actions.append(_action("update_job", job.id, **values))
            if "closed" in expected:
                actions.append(_action("close_job", job.id, outcome=expected["closed"]))
            if "part" in expected:
                part = _find_part(job, expected["part"])
                if part is not None:
                    actions.append(
                        _action("update_part", job.id, part.id, **_part_fields(expected))
                    )
                else:
                    actions.append(
                        _action(
                            "add_part",
                            job.id,
                            part_description=expected["part"],
                            **_part_fields(expected),
                        )
                    )
        elif "new" in expected:
            actions.append(_action("create_job", nickname=str(expected["new"]).title(), **values))
            if "part" in expected:
                actions.append(
                    _action("add_part", part_description=expected["part"], **_part_fields(expected))
                )
        elif "ask" in expected:
            actions.append(
                _action(
                    "ask_clarification",
                    text="¿De qué coche me hablas?",
                    held_summary="pendiente de saber el coche",
                    candidates=[by_name[name].id for name in expected["ask"]],
                )
            )
        elif "closure" in expected:
            actions.append(_action("set_closure", day=expected["closure"], closed=True))
        elif "plan" in expected:
            actions.append(_action("request_plan", day=expected.get("day")))
        elif "no_change" in expected:
            actions.append(_action("reply", text="Vale."))
    return actions


@dataclass
class _Scripted:
    actions: list[Action] = field(default_factory=list)

    def extract(self, ctx: ExtractionContext) -> ExtractionResult:
        return ExtractionResult(actions=self.actions, usage=Usage(model="self-check"))


# --- scoring --------------------------------------------------------------------------------


def _guarded(job: Job) -> dict[str, Any]:
    return {
        "estimate_minutes": job.estimate_minutes,
        "promised_date": job.promised_date,
        "plate": job.vehicle.plate,
        "owner_name": job.vehicle.owner_name,
        "parts": {p.id: p.expected_date for p in job.parts},
    }


def _value(job: Job, name: str) -> Any:
    if name == "priority":
        return job.priority_override
    if name == "remaining_minutes":
        return job.remaining_minutes
    if name in VEHICLE_FIELDS:
        return getattr(job.vehicle, name)
    return getattr(job, name)


def _same(actual: Any, wanted: Any) -> bool:
    if isinstance(actual, date):
        return bool(actual.isoformat() == wanted)
    if isinstance(wanted, str):
        return bool(actual is not None and _plain(actual) == _plain(wanted))
    return bool(actual == wanted)


def _check(result: CaseResult, ok: bool, problem: str) -> None:
    result.fields_total += 1
    if ok:
        result.fields_ok += 1
    else:
        result.problems.append(problem)


def _check_job(result: CaseResult, job: Job, expected: dict[str, Any], label: str) -> None:
    for name, wanted in expected.get("set", {}).items():
        actual = _value(job, name)
        _check(result, _same(actual, wanted), f"{label}: {name} is {actual!r}, expected {wanted!r}")
    if "closed" in expected:
        _check(
            result,
            job.status == expected["closed"],
            f"{label}: status is {job.status!r}, expected {expected['closed']!r}",
        )
    if "part" in expected:
        part = _find_part(job, expected["part"])
        _check(result, part is not None, f"{label}: no part matching {expected['part']!r}")
        if part is not None and "part_status" in expected:
            _check(
                result,
                part.status == expected["part_status"],
                f"{label}: part {part.description!r} is {part.status!r}, "
                f"expected {expected['part_status']!r}",
            )
        if part is not None and "expected_date" in expected:
            _check(
                result,
                _same(part.expected_date, expected["expected_date"]),
                f"{label}: part {part.description!r} expected on {part.expected_date}, "
                f"should be {expected['expected_date']}",
            )


def _allowed_changes(expected: dict[str, Any]) -> set[str]:
    allowed = set(expected.get("set", {}))
    if "remaining_minutes" in allowed:
        allowed.add("estimate_minutes")  # "two hours left" moves the total
    return allowed


def score(
    session: Session,
    garage: Garage,
    case: Case,
    message: Message,
    before: dict[int, dict[str, Any]],
    by_name: dict[str, Job],
    replies: list[str],
) -> CaseResult:
    result = CaseResult(case, replies=replies, actions=list(message.meta.get("actions", [])))
    if message.status != MessageStatus.DONE:
        result.car_ok = False
        result.problems.append(f"the message was not processed: {message.error}")
        result.fields_total = 1
        return result

    session.expire_all()
    jobs = _jobs(session, garage)
    seeded = {job.id: job for job in jobs if job.id in before}
    new_jobs = [job for job in jobs if job.id not in before]
    touched = {
        event.job_id
        for event in session.scalars(
            select(JobEvent).where(JobEvent.message_id == message.id, JobEvent.undone.is_(False))
        )
        if event.job_id in seeded
    }
    asked = list(
        session.scalars(select(Clarification).where(Clarification.message_id == message.id))
    )

    wanted_cars = {by_name[e["car"]].id for e in case.expect if "car" in e}
    wanted_new = [e for e in case.expect if "new" in e]
    wants_question = any("ask" in e for e in case.expect)
    allowed: dict[int, set[str]] = {}
    expected_parts: dict[int, list[str]] = {}

    if touched != wanted_cars:
        result.car_ok = False
        names = sorted(seeded[i].vehicle.nickname for i in touched ^ wanted_cars)
        result.problems.append(f"wrong cars changed or missed: {', '.join(names)}")
    if wants_question and not asked:
        result.car_ok = False
        result.problems.append("it should have asked which car, and did not")

    unmatched = list(new_jobs)
    for expected in wanted_new:
        token = _plain(expected["new"])
        match = next(
            (
                job
                for job in unmatched
                if token in _plain(f"{job.vehicle.nickname} {job.vehicle.make} {job.vehicle.model}")
            ),
            None,
        )
        if match is None:
            result.car_ok = False
            result.problems.append(f"no new car matching {expected['new']!r}")
            continue
        unmatched.remove(match)
        allowed[match.id] = _allowed_changes(expected)
        if "part" in expected:
            expected_parts.setdefault(match.id, []).append(expected["part"])
        _check_job(result, match, expected, match.vehicle.nickname)
    if unmatched:
        result.car_ok = False
        extra = ", ".join(job.vehicle.nickname for job in unmatched)
        result.problems.append(f"created a car nobody mentioned: {extra}")

    for expected in case.expect:
        if "car" in expected:
            job = seeded[by_name[expected["car"]].id]
            allowed.setdefault(job.id, set()).update(_allowed_changes(expected))
            if "part" in expected:
                expected_parts.setdefault(job.id, []).append(expected["part"])
            _check_job(result, job, expected, expected["car"])
        elif "ask" in expected and expected["ask"] and asked:
            offered = {int(o["job_id"]) for item in asked for o in item.options if o.get("job_id")}
            wanted = {by_name[name].id for name in expected["ask"]}
            _check(result, wanted <= offered, "the question did not offer the right cars")
        elif "closure" in expected:
            found = session.scalars(
                select(Closure).where(
                    Closure.garage_id == garage.id,
                    Closure.day == date.fromisoformat(expected["closure"]),
                )
            ).first()
            _check(result, found is not None, f"no closed day on {expected['closure']}")
        elif "plan" in expected:
            _check(
                result,
                any(f"*Plan {expected['plan']}*" in reply for reply in replies),
                f"no plan for {expected['plan']} was sent",
            )

    # Inventions: a guarded value that changed without the note giving it.
    for job in jobs:
        was = before.get(job.id, {"parts": {}})
        now_values = _guarded(job)
        for name in GUARDED_FIELDS:
            if now_values[name] != was.get(name) and name not in allowed.get(job.id, set()):
                result.inventions.append(
                    f"{job.vehicle.nickname}: {name} set to {now_values[name]!r}"
                )
        wanted_parts = [_plain(token) for token in expected_parts.get(job.id, [])]
        for part in job.parts:
            known = part.id in was["parts"]
            expected_here = any(token in _plain(part.description) for token in wanted_parts)
            if not known and not expected_here:
                result.inventions.append(f"{job.vehicle.nickname}: part {part.description!r}")
            elif known and part.expected_date != was["parts"][part.id] and not expected_here:
                result.inventions.append(
                    f"{job.vehicle.nickname}: {part.description!r} date set to {part.expected_date}"
                )
    return result


# --- running --------------------------------------------------------------------------------


def _run(
    session: Session,
    folder: Path,
    extractor: Extractor | None,
    limit: int | None,
    settings: Settings,
) -> Report:
    spec, cases = load_cases(folder)
    if limit:
        cases = cases[:limit]
    today = date.fromisoformat(spec["today"])
    now = datetime(today.year, today.month, today.day, 9, 0, tzinfo=UTC)  # 10:00 in Madrid
    self_check = extractor is None
    report = Report([], model="self-check" if self_check else settings.anthropic_model,
                    self_check=self_check)  # fmt: skip

    for index, case in enumerate(cases, start=1):
        garage = _seed(session, spec, index, now)
        session.commit()
        jobs = _jobs(session, garage)
        by_name = {job.vehicle.nickname: job for job in jobs}
        before = {job.id: _guarded(job) for job in jobs}
        whatsapp = LogClient()
        reader: Extractor = (
            _Scripted(expected_actions(case, by_name)) if extractor is None else extractor
        )
        message = ingest(
            session,
            Inbound(
                wa_id=f"wamid.eval{index}",
                from_number=garage.mechanics[0].whatsapp_number,
                type="text",
                raw_type="text",
                body=case.say,
            ),
            now,
        )
        if message is None:
            raise RuntimeError(f"case {case.id}: the message was not accepted")
        session.flush()
        deps = Deps(settings=settings, whatsapp=whatsapp, extractor=reader)
        process_message(session, message, deps, now)
        replies = [str(entry["body"]) for entry in whatsapp.sent]
        report.results.append(score(session, garage, case, message, before, by_name, replies))
        report.input_tokens += message.llm_input_tokens or 0
        report.output_tokens += message.llm_output_tokens or 0
        report.cache_read_tokens += message.llm_cache_read_tokens or 0
    return report


def run_evals(
    folder: str | Path,
    *,
    extractor: Extractor | None = None,
    limit: int | None = None,
    settings: Settings | None = None,
    session_factory: Callable[[], Session] | None = None,
) -> Report:
    """Run the cases. `extractor=None` is the self-check. Leaves nothing in the database."""
    settings = settings or Settings()
    # With one attempt, a model failure fails its case at once instead of waiting to retry.
    settings = settings.model_copy(update={"max_processing_attempts": 1})
    if session_factory is not None:
        return _run(session_factory(), Path(folder), extractor, limit, settings)
    connection = db.get_engine().connect()
    outer = connection.begin()
    session = sessionmaker(
        bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False
    )()
    try:
        return _run(session, Path(folder), extractor, limit, settings)
    finally:
        session.close()
        outer.rollback()
        connection.close()


def render_report(report: Report, run_on: date) -> str:
    def pct(value: float) -> str:
        return f"{value * 100:.1f}%"

    passed = sum(r.passed for r in report.results)
    lines = [
        "# ADM Taller: evaluation of the model's reading",
        "",
        f"Run on {run_on.isoformat()}. Model: `{report.model}`. "
        f"{len(report.results)} notes, {passed} fully right.",
        "",
    ]
    if report.self_check:
        lines += [
            "**This is a self-check.** The expected answers were fed back in instead of "
            "calling the model. It shows the harness and the case file are sound. It says "
            "nothing about how well the model reads notes.",
            "",
        ]
    lines += [
        "| Measure | Result | Target |",
        "|---|---|---|",
        f"| Car match | {pct(report.car_match)} | at least {pct(CAR_MATCH_TARGET)} |",
        f"| Fields | {pct(report.field_accuracy)} | at least {pct(FIELD_TARGET)} |",
        f"| Inventions | {report.inventions} | {MAX_INVENTIONS} |",
        "",
        ("Targets met." if report.meets_targets else "**Targets not met.**"),
        "",
    ]
    if not report.self_check:
        lines += [
            f"Tokens: {report.input_tokens:,} input, {report.cache_read_tokens:,} read from "
            f"cache, {report.output_tokens:,} output.",
            "",
        ]
    failures = [r for r in report.results if not r.passed]
    if failures:
        lines += ["## Notes that went wrong", ""]
    for result in failures:
        lines += [f"### {result.case.id}", "", f"> {result.case.say}", ""]
        lines += [f"- {problem}" for problem in result.problems]
        lines += [f"- invented: {item}" for item in result.inventions]
        if result.actions:
            compact = json.dumps(result.actions, ensure_ascii=False)
            lines += ["", "Model's actions:", "", "```json", compact, "```"]
        lines.append("")
    return "\n".join(lines)
