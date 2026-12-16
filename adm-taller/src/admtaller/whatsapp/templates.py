"""The message templates that must be registered with Meta before going live.

WhatsApp only allows free-form messages within 24 hours of the mechanic's last message.
Anything sent outside that window has to use one of these pre-approved templates. They are
registered by hand in WhatsApp Manager (see docs/whatsapp-setup.md); the text here is the
source of truth, and `admtaller print-templates` prints it ready to paste.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

BUTTON_PLAN = "ver_plan"
BUTTON_REVIEW = "ver_repaso"


@dataclass(frozen=True)
class Template:
    name: str
    purpose: str
    body: str  # {{1}}, {{2}}... are filled in when sending
    example: tuple[str, ...]
    button_text: str | None = None  # quick-reply button
    button_payload: str | None = None
    category: str = "UTILITY"

    def render(self, params: Sequence[str]) -> str:
        text = self.body
        for index, value in enumerate(params, start=1):
            text = text.replace(f"{{{{{index}}}}}", str(value))
        if self.button_text:
            text += f"\n[{self.button_text}]"
        return text


TEMPLATES: dict[str, Template] = {
    t.name: t
    for t in (
        Template(
            name="bienvenida",
            purpose="First contact after the garage is created in the dashboard.",
            body=(
                "Hola {{1}}, soy ADM Taller, el ayudante que organiza el trabajo de {{2}}. "
                "Cuéntame por audio o por escrito los coches que tienes en el taller y te "
                "preparo el plan de cada día. Responde a este mensaje para empezar."
            ),
            example=("Paco", "Taller Paco"),
        ),
        Template(
            name="plan_del_dia",
            purpose=(
                "Morning plan for garages with automatic sending switched on, when the "
                "24-hour window is closed."
            ),
            body=(
                "Buenos días, {{1}}. Ya tienes el plan del {{2}}: {{3}} coches en la lista "
                "y {{4}} piezas por confirmar. Pulsa el botón y te lo mando."
            ),
            example=("Paco", "lunes 8 feb", "5", "2"),
            button_text="Ver plan",
            button_payload=BUTTON_PLAN,
        ),
        Template(
            name="revision_fin_de_dia",
            purpose=(
                "End-of-day check for garages with automatic sending switched on, when "
                "the 24-hour window is closed."
            ),
            body=(
                "Hola {{1}}, antes de cerrar el día me quedan cosas por repasar contigo "
                "({{2}}). Pulsa el botón y te las digo."
            ),
            example=("Paco", "3"),
            button_text="Ver repaso",
            button_payload=BUTTON_REVIEW,
        ),
        Template(
            name="cuenta_suspendida",
            purpose="Sent once when the owner deactivates a garage.",
            body=(
                "Hola {{1}}, el servicio de ADM Taller para {{2}} está en pausa. Todos tus "
                "datos siguen guardados. Para reactivarlo, habla con ADM."
            ),
            example=("Paco", "Taller Paco"),
        ),
        Template(
            name="cuenta_reactivada",
            purpose="Sent when the owner reactivates a garage.",
            body=(
                "Hola {{1}}, el servicio de ADM Taller para {{2}} vuelve a estar activo. "
                "Mándame un audio cuando quieras y seguimos donde lo dejamos."
            ),
            example=("Paco", "Taller Paco"),
        ),
    )
}


def render_template(name: str, params: Sequence[str]) -> str:
    """The text the mechanic will see. Stored with the outbound message for support."""
    return TEMPLATES[name].render(params)
