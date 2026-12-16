"""The evaluation harness, checked without the model: expected answers fed back in."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from sqlalchemy.orm import Session

from admtaller.evaluation import expected_actions, load_cases, render_report, run_evals
from tests.helpers import act

EVALS = Path(__file__).resolve().parents[1] / "evals"


def test_case_file_is_large_enough_and_every_case_is_sound(session: Session):
    _, cases = load_cases(EVALS)
    assert len(cases) >= 50 and len({case.id for case in cases}) == len(cases)

    report = run_evals(EVALS, session_factory=lambda: session)
    wrong = [(r.case.id, r.problems, r.inventions) for r in report.results if not r.passed]
    assert wrong == []
    assert report.car_match == 1.0 and report.field_accuracy == 1.0 and report.inventions == 0
    assert report.meets_targets
    assert "**This is a self-check.**" in render_report(report, date(2027, 2, 8))


class _Wrong:
    """A reader that picks the wrong Golf, invents a time and a date, and adds a part."""

    def __init__(self) -> None:
        self.calls = 0

    def extract(self, ctx):  # type: ignore[no-untyped-def]
        from admtaller.extraction.client import ExtractionResult

        self.calls += 1
        gris = next(job.job_id for job in ctx.open_jobs if job.nickname == "Golf gris")
        return ExtractionResult(
            actions=[
                act("update_job", gris, remaining_minutes=120, promised_date="2027-02-09"),
                act("add_part", gris, part_description="disco de embrague"),
            ]
        )


def test_scoring_catches_wrong_car_wrong_fields_and_inventions(session: Session):
    report = run_evals(EVALS, extractor=_Wrong(), limit=11, session_factory=lambda: session)
    result = next(r for r in report.results if r.case.id == "upd-01")  # "al golf azul..."

    assert not result.car_ok and not result.passed
    assert any("wrong cars changed or missed" in p for p in result.problems)
    assert any("remaining_minutes" in p for p in result.problems)  # the blue Golf is unchanged
    assert any("promised_date" in item for item in result.inventions)
    assert any("disco de embrague" in item for item in result.inventions)
    assert not report.meets_targets
    text = render_report(report, date(2027, 2, 8))
    assert "**Targets not met.**" in text and "### upd-01" in text


def test_expected_actions_cover_every_kind_of_expectation(session: Session):
    _, cases = load_cases(EVALS)
    kinds = {key for case in cases for item in case.expect for key in item}
    assert {"car", "new", "ask", "closure", "plan", "no_change", "part", "closed"} <= kinds
    assert callable(expected_actions)
