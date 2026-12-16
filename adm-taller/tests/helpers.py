"""Small builders shared by tests."""

from __future__ import annotations

from typing import Any

from admtaller.extraction.schema import Action, FieldValue


def act(
    type: str,
    job_id: int = 0,
    *,
    part_id: int = 0,
    confidence: float = 1.0,
    text: str = "",
    candidates: tuple[int, ...] = (),
    **fields: Any,
) -> Action:
    """Build an action the way the model would return it (every value as text)."""
    return Action(
        type=type,  # type: ignore[arg-type]
        job_id=job_id,
        part_id=part_id,
        confidence=confidence,
        fields=[FieldValue(name=k, value=str(v)) for k, v in fields.items()],  # type: ignore[arg-type]
        text=text,
        candidate_job_ids=list(candidates),
    )
