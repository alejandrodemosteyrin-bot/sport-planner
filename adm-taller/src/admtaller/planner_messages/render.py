"""Renders everything the mechanic reads, in informal Spain Spanish.

WhatsApp formatting only: *bold*, _italics_, line breaks and simple lists. The plan is
kept under a character budget; cars waiting on parts move to a second message if needed.

Confirmations are built by code from the changes that were actually applied, so the
assistant can never confirm something that validation rejected.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from admtaller.planner_messages import es

FOOTER = "Responde con un audio si algo cambia."
UNDO_HINT = "¿Algo mal? Responde *deshacer*."


# --- view models (already resolved to labels; no database objects) -----------------------


@dataclass(frozen=True)
class PlanLine:
    start: datetime
    end: datetime
    vehicle: str
    work: str | None = None
    promised_date: date | None = None
    finishes: bool = True
    # The stretches actually worked, when the slot is interrupted by the lunch break.
    pieces: tuple[tuple[datetime, datetime], ...] = ()


@dataclass(frozen=True)
class PartCheck:
    part: str
    vehicle: str
    ordered: bool  # False: still has to be ordered
    expected_date: date | None = None


@dataclass(frozen=True)
class BlockedLine:
    vehicle: str
    parts: str
    expected_date: date | None = None


@dataclass(frozen=True)
class RiskLine:
    vehicle: str
    promised_date: date
    reason: str  # engine RISK_* constant
    remaining_minutes: int | None = None


@dataclass(frozen=True)
class EstimateLine:
    vehicle: str
    work: str | None = None


@dataclass(frozen=True)
class PlanView:
    day: date  # the day being planned
    today: date  # the day the message is sent
    hours_label: str | None  # "8:00–18:00"; None when the day has no working hours left
    part_checks: tuple[PartCheck, ...] = ()
    lines: tuple[PlanLine, ...] = ()
    blocked: tuple[BlockedLine, ...] = ()
    at_risk: tuple[RiskLine, ...] = ()
    needs_estimate: tuple[EstimateLine, ...] = ()
    deferred_count: int = 0
    open_job_count: int = 0
    closed_today_reason: str | None = None  # set when today itself is not a working day
    # Mid-day plans count on the last plan having been followed (see assumed_progress).
    presumed_done: tuple[str, ...] = ()  # their planned time has passed, no word yet
    assumes_progress: bool = False  # a car in the list is counted as partly done


@dataclass(frozen=True)
class Change:
    """One applied change, ready to be confirmed back to the mechanic."""

    kind: str
    vehicle: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EodView:
    today: date
    untouched: tuple[str, ...] = ()  # planned today, no update received
    missing_estimate: tuple[str, ...] = ()
    missing_plate: tuple[str, ...] = ()
    pending_questions: tuple[str, ...] = ()


# --- plan ---------------------------------------------------------------------------------


def _plan_header(view: PlanView) -> str:
    title = f"*Plan {es.day_header(view.day)}*"
    return f"{title} · {view.hours_label}" if view.hours_label else title


def _line_note(line: PlanLine, day: date, today: date) -> str:
    notes: list[str] = []
    if line.promised_date is not None:
        if line.promised_date < day:
            notes.append("con retraso")
        elif line.promised_date == day:
            notes.append("entrega hoy" if day == today else "entrega ese día")
        elif (line.promised_date - day).days == 1:
            notes.append(f"entrega {es.relative_day(line.promised_date, today)}")
    if not line.finishes:
        notes.append("sigue otro día")
    return f" ({', '.join(notes)})" if notes else ""


def _work_lines(view: PlanView) -> list[str]:
    out: list[str] = []
    for n, line in enumerate(view.lines, start=1):
        stretches = line.pieces if len(line.pieces) > 1 else ((line.start, line.end),)
        when = " y ".join(f"{es.clock(a)}–{es.clock(b)}" for a, b in stretches)
        parts = [when, line.vehicle]
        if line.work:
            parts.append(line.work)
        out.append(f"{n}. {' · '.join(parts)}{_line_note(line, view.day, view.today)}")
    return out


def _part_check_lines(view: PlanView) -> list[str]:
    out: list[str] = []
    for n, check in enumerate(view.part_checks, start=1):
        name = es.capitalize_first(check.part)
        if check.ordered:
            out.append(f"{n}. {name} ({check.vehicle}): ¿ha llegado? Si no, llama al proveedor.")
        else:
            out.append(f"{n}. {name} ({check.vehicle}): falta pedirlo.")
    return out


def _blocked_lines(view: PlanView) -> list[str]:
    out: list[str] = []
    for item in view.blocked:
        if item.expected_date is None:
            when = "sin fecha de llegada"
        elif item.expected_date < view.today:
            when = f"tenía que llegar {es.relative_day(item.expected_date, view.today)}"
        else:
            when = f"llega {es.relative_day(item.expected_date, view.today)}"
        out.append(f"• {item.vehicle} · {item.parts} · {when}")
    return out


def _risk_lines(view: PlanView) -> list[str]:
    out: list[str] = []
    for risk in view.at_risk:
        promised = f"prometido {es.relative_day(risk.promised_date, view.today)}"
        if risk.reason == "overdue":
            tail = "va con retraso"
        elif risk.reason == "waiting_parts":
            tail = "sigue esperando piezas"
        elif risk.remaining_minutes:
            tail = f"faltan {es.duration(risk.remaining_minutes)} de trabajo"
        else:
            tail = "no da tiempo"
        out.append(f"• {risk.vehicle} · {promised}, {tail}")
    return out


def render_plan(view: PlanView, max_chars: int = 1500, lead: str | None = None) -> list[str]:
    """One or two WhatsApp messages with the plan for `view.day`."""
    sections: list[str] = [lead] if lead else []
    intro: list[str] = []
    if view.closed_today_reason:
        intro.append(f"Hoy el taller está cerrado ({view.closed_today_reason}).")
    elif view.day != view.today:
        intro.append("Por hoy ya no quedan horas de trabajo.")
    if intro:
        intro.append(f"Te paso el plan del {es.day_header(view.day)}.")
        sections.append(" ".join(intro))

    sections.append(_plan_header(view))

    if view.open_job_count == 0:
        sections.append(
            "No tengo ningún coche apuntado. Mándame un audio con lo que tienes en el taller."
        )
        return ["\n\n".join(sections)]

    checks = _part_check_lines(view)
    if checks:
        sections.append("*Confirma piezas*\n" + "\n".join(checks))

    work = _work_lines(view)
    title = "*Trabajo de hoy*" if view.day == view.today else "*Trabajo del día*"
    if work:
        body = "\n".join(work)
        if view.deferred_count:
            noun = "coche queda" if view.deferred_count == 1 else "coches quedan"
            body += f"\n_{view.deferred_count} {noun} para otro día._"
        if view.assumes_progress:
            body += "\n_Cuento con que vas según el plan. Si no, dímelo._"
        sections.append(f"{title}\n{body}")
    else:
        sections.append(f"{title}\nNo hay ningún trabajo listo para empezar.")

    if view.presumed_done:
        names = "\n".join(f"• {name}" for name in view.presumed_done)
        sections.append(f"*Según el plan, ya terminados*\n{names}\nSi alguno no lo está, dímelo.")

    estimates = [
        f"• {item.vehicle}{' · ' + item.work if item.work else ''}: ¿cuánto tiempo necesitas?"
        for item in view.needs_estimate
    ]
    if estimates:
        sections.append("*Falta tiempo estimado*\n" + "\n".join(estimates))

    blocked = _blocked_lines(view)
    blocked_section = "*Esperando piezas*\n" + "\n".join(blocked) if blocked else None

    risks = _risk_lines(view)
    if risks:
        sections.append("*En riesgo*\n" + "\n".join(risks))

    with_blocked = sections + ([blocked_section] if blocked_section else []) + [FOOTER]
    single = "\n\n".join(with_blocked)
    if len(single) <= max_chars or not blocked_section:
        return [single]
    return ["\n\n".join(sections + [FOOTER]), blocked_section]


# --- confirmations ------------------------------------------------------------------------

_STATUS_PHRASES = {
    "pending": "pendiente",
    "in_progress": "en marcha",
    "paused": "en pausa",
    "waiting_parts": "esperando piezas",
    "done": "terminado",
    "delivered": "entregado",
    "cancelled": "cancelado",
}
_PART_STATUS_PHRASES = {
    "needed": "falta pedir",
    "ordered": "pedido",
    "arrived": "ha llegado",
    "cancelled": "ya no hace falta",
}


def _job_detail_phrases(details: dict[str, Any], today: date) -> list[str]:
    phrases: list[str] = []
    if details.get("work_needed"):
        phrases.append(str(details["work_needed"]))
    elif details.get("description"):
        phrases.append(str(details["description"]))
    if "status" in details:
        phrases.append(_STATUS_PHRASES.get(str(details["status"]), str(details["status"])))
    if details.get("estimate_minutes"):
        phrases.append(f"tiempo {es.duration(int(details['estimate_minutes']))}")
    if "promised_date" in details:
        promised = details["promised_date"]
        if promised is None:
            phrases.append("sin fecha de entrega")
        else:
            phrases.append(f"entrega {es.relative_day(promised, today)}")
    if "priority_override" in details:
        phrases.append("urgente" if details["priority_override"] else "ya no es urgente")
    if details.get("plate"):
        phrases.append(f"matrícula {details['plate']}")
    for key, label in (("make", "marca"), ("model", "modelo"), ("color", "color")):
        if details.get(key) and details.get("show_vehicle_fields"):
            phrases.append(f"{label} {details[key]}")
    if details.get("owner_name"):
        phrases.append(f"cliente {details['owner_name']}")
    if details.get("nickname") and details.get("renamed"):
        phrases.append(f"ahora lo llamo «{details['nickname']}»")
    if "splittable" in details:
        phrases.append(
            "se puede repartir en varios días" if details["splittable"] else "de un tirón"
        )
    return phrases


def _part_phrase(details: dict[str, Any], today: date) -> str:
    name = str(details.get("part", "pieza"))
    status = str(details.get("status", ""))
    expected = details.get("expected_date")
    if status == "ordered" and expected is not None:
        return f"{name}: pedido, llega {es.relative_day(expected, today)}"
    if status == "needed" and expected is not None:
        return f"{name}: falta pedir, lo esperas {es.relative_day(expected, today)}"
    phrase = _PART_STATUS_PHRASES.get(status)
    if phrase is None and expected is not None:
        return f"{name}: llega {es.relative_day(expected, today)}"
    return f"{name}: {phrase or 'apuntado'}"


def render_change(change: Change, today: date) -> str:
    d = change.details
    if change.kind == "job_created":
        phrases = _job_detail_phrases(d, today)
        return f"• Nuevo: {change.vehicle}" + (f" · {', '.join(phrases)}" if phrases else "")
    if change.kind == "job_updated":
        phrases = _job_detail_phrases(d, today)
        return f"• {change.vehicle}: {', '.join(phrases) if phrases else 'actualizado'}"
    if change.kind in ("part_added", "part_updated"):
        return f"• {change.vehicle} · {_part_phrase(d, today)}"
    if change.kind == "time_logged":
        line = f"• {change.vehicle}: {es.duration(int(d['minutes']))} más de trabajo"
        if d.get("remaining_minutes"):
            line += f", quedan {es.duration(int(d['remaining_minutes']))}"
        return line
    if change.kind == "job_closed":
        return f"• {change.vehicle}: {_STATUS_PHRASES.get(str(d.get('status')), 'cerrado')}"
    if change.kind == "job_ready":
        return f"• {change.vehicle}: ya tiene todas las piezas, vuelve al plan"
    if change.kind == "closure_set":
        return f"• Taller cerrado {es.relative_day(d['day'], today)}"
    if change.kind == "closure_removed":
        return f"• El taller abre {es.relative_day(d['day'], today)}"
    return f"• {change.vehicle}: actualizado"


def render_confirmation(
    changes: Sequence[Change],
    today: date,
    question: str | None = None,
    reply: str | None = None,
    rejected: int = 0,
    missing_estimates: Sequence[str] = (),
) -> str | None:
    """The reply after processing a message. None when there is nothing to say.

    At most one question goes out per reply: a clarifying question takes the place of
    the request for missing time estimates, which the plan and the review will repeat.
    """
    blocks: list[str] = []
    if changes:
        lines = [render_change(c, today) for c in changes]
        blocks.append("*Apuntado*\n" + "\n".join(lines))
    if reply:
        blocks.append(reply.strip())
    if rejected:
        blocks.append(
            "Hay una cosa de tu mensaje que no pude apuntar. Repítemela si ves que falta."
        )
    if question:
        blocks.append(question)
    elif missing_estimates:
        names = ", ".join(missing_estimates)
        blocks.append(f"Me falta el tiempo de: {names}. ¿Cuánto calculas?")
    if changes and not question:
        blocks.append(UNDO_HINT)
    return "\n\n".join(blocks) if blocks else None


def render_question(question: str, options: Sequence[tuple[int, str]]) -> str:
    """A clarifying question with numbered options the mechanic can answer by number."""
    lines = [question.strip()]
    lines += [f"{n}. {label}" for n, label in options]
    if options:
        lines.append("Dime el número o el coche.")
    return "\n".join(lines)


def render_undo(changes_reverted: int) -> str:
    if changes_reverted == 0:
        return "No tengo ningún cambio reciente que deshacer."
    return "Hecho: he deshecho lo último que apunté."


# --- end-of-day check ---------------------------------------------------------------------


def render_eod_check(view: EodView) -> str | None:
    """A short optional check at closing time. None when there is nothing to ask."""
    sections: list[str] = []
    if view.untouched:
        lines = "\n".join(f"• {name}" for name in view.untouched)
        sections.append(f"*¿Cómo quedaron?*\n{lines}")
    if view.pending_questions:
        lines = "\n".join(f"• {q}" for q in view.pending_questions)
        sections.append(f"*Me quedó una duda*\n{lines}")
    if view.missing_estimate:
        lines = "\n".join(f"• {name}" for name in view.missing_estimate)
        sections.append(f"*¿Cuánto tiempo necesitan?*\n{lines}")
    if view.missing_plate:
        lines = "\n".join(f"• {name}" for name in view.missing_plate)
        sections.append(f"*Sin matrícula*\n{lines}")
    if not sections:
        return None
    header = f"*Repaso del {es.day_header(view.today)}*"
    footer = "Si quieres, cuéntamelo en un audio. Si no, mañana seguimos con lo que hay."
    return "\n\n".join([header, *sections, footer])


# --- fixed messages -----------------------------------------------------------------------

MSG_AUDIO_FAILED = "No pude escuchar el audio. ¿Me lo mandas otra vez o me lo escribes?"
MSG_PROCESSING_FAILED = (
    "Ahora mismo no puedo apuntarlo. Tu mensaje está guardado y lo proceso en cuanto pueda."
)
MSG_PAUSED = (
    "El servicio de ADM Taller está en pausa para este taller. "
    "Tus mensajes quedan guardados. Habla con ADM para reactivarlo."
)
MSG_COULD_NOT_PROCESS = "No he podido apuntar ese mensaje. ¿Me lo repites de otra forma?"
MSG_AUDIO_NOT_AVAILABLE = "Todavía no puedo escuchar audios. Escríbemelo, por favor."
MSG_REVIEW_NOTHING = "Todo al día: no me falta nada por saber de los coches de hoy."
PLAN_CHANGED_LEAD = "Con esto cambia el plan:"
MSG_UNSUPPORTED = "Solo entiendo audios y mensajes de texto. ¿Me lo cuentas con un audio?"
MSG_IMAGE_STORED = "Foto guardada. Cuéntame en un audio de qué coche es y qué hay que hacer."
MSG_NOTHING_UNDERSTOOD = (
    "No me ha quedado claro qué apuntar. ¿Me lo dices de otra forma? "
    "Por ejemplo: «El Golf azul necesita pastillas, dos horas, para el jueves»."
)
