"""The simulated week must keep running, give the same text every time, and end well."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from admtaller.models import Job
from admtaller.simulate import OPENING_CARS, run_simulated_week

COMMITTED = Path(__file__).resolve().parents[1] / "docs" / "simulated-week.md"


def test_simulated_week_matches_the_document_and_keeps_every_promise(
    session: Session, tmp_path: Path
):
    output = tmp_path / "week.md"
    run_simulated_week(output, session_factory=lambda: session)
    text = output.read_text(encoding="utf-8")

    # The document the owner signs off is the one this code produces. If a scheduling
    # rule changes, run `admtaller simulate-week` and read the difference.
    assert text == COMMITTED.read_text(encoding="utf-8")
    assert "Promised dates: 9 kept, 0 late." in text
    assert "10 cars finished, 10 still open." in text
    assert f"{len(OPENING_CARS)} open on Monday morning" in text

    # Tuesday is a national holiday: the plan asked for that day is Wednesday's.
    assert "Hoy el taller está cerrado (festivo: Fiesta Nacional de España)." in text
    # The Monday the mechanic closes for the town fair is skipped on Friday evening.
    assert "Te paso el plan del martes 19 oct." in text
    # The only car that could not make its date is flagged the day its part is late.
    assert "Transit de Frutas Leal · prometido hoy, sigue esperando piezas" in text
    # No car is ever flagged just because the mechanic had not reported on it yet.
    risk_lines = [line for line in text.splitlines() if "prometido" in line and "faltan" in line]
    assert all("Transit de Frutas Leal" in line for line in risk_lines)

    assert session.scalar(select(func.count()).select_from(Job)) == 20
