"""Fill a development database with made-up garages so the dashboard has something to show.

Everything here is invented: names, numbers (+34 600 000 0xx is not assigned to anyone
we know of) and cars. Never run this against production.

    python scripts/seed_demo.py
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import select

from admtaller.admin.garages import audit
from admtaller.config import get_settings
from admtaller.db import session_scope
from admtaller.models import (
    Direction,
    Garage,
    Job,
    Mechanic,
    Message,
    MessageStatus,
    MessageType,
    Part,
    Payment,
    Vehicle,
)

GARAGES = [
    # name, mechanic, number, region, status, paid-until offset in days, open cars
    ("Taller Paco", "Paco", "+34600000011", "AN", "active", 18, 7),
    ("Mecánica Hermanos Ruiz", "Antonio", "+34600000012", "AN", "active", 3, 12),
    ("Talleres La Rotonda", "Maribel", "+34600000013", "MD", "active", -6, 19),
    ("Autos Benítez", "Juan", "+34600000014", "VC", "active", -14, 9),
    ("Taller El Cruce", "Rafa", "+34600000015", "AN", "suspended", -31, 4),
    ("Neumáticos y Mecánica Sol", "Loli", "+34600000016", "MC", "active", None, 2),
    ("Taller Vega", "Manolo", "+34600000017", "CM", "cancelled", -70, 0),
]
CARS = [
    ("Golf azul", "cambiar pastillas y discos", 150, 1, "in_progress"),
    ("Ibiza rojo", "junta de la tapa de balancines", 120, 3, "pending"),
    ("Passat gris", "embrague", 360, 4, "waiting_parts"),
    ("Clio blanco", "ruido en el motor", None, None, "pending"),
    ("Berlingo de la panadería", "correa de distribución", 300, 2, "pending"),
    ("Focus negro", "amortiguadores traseros", 180, None, "pending"),
    ("Corsa de Marta", "ITV: luces y escape", 90, 5, "paused"),
]


def main() -> int:
    if get_settings().app_env == "production":
        print("Refusing to seed a production database.", file=sys.stderr)
        return 1
    now = datetime.now(UTC)
    today = now.date()
    with session_scope() as session:
        if session.scalars(select(Garage).limit(1)).first() is not None:
            print("The database already has garages. Nothing added.")
            return 0
        for name, mechanic_name, number, region, status, paid_offset, cars in GARAGES:
            garage = Garage(
                name=name,
                region=region,
                status=status,
                paid_until=today + timedelta(days=paid_offset) if paid_offset is not None else None,
                created_at=now - timedelta(days=95),
                welcome_sent_at=now - timedelta(days=95),
                work_start=time(8, 0),
                work_end=time(18, 0),
            )
            if status == "suspended":
                garage.suspended_at = now - timedelta(days=4)
                garage.suspend_reason = "Payment more than 10 days overdue"
            if status == "cancelled":
                garage.cancelled_at = now - timedelta(days=20)
            mechanic = Mechanic(
                name=mechanic_name,
                whatsapp_number=number,
                last_inbound_at=now - timedelta(hours=3 + len(name) % 40),
            )
            garage.mechanics.append(mechanic)
            session.add(garage)
            session.flush()
            for index in range(cars):
                nickname, work, minutes, promised, job_status = CARS[index % len(CARS)]
                label = nickname if index < len(CARS) else f"{nickname} ({index // len(CARS) + 1})"
                vehicle = Vehicle(garage_id=garage.id, nickname=label)
                job = Job(
                    garage_id=garage.id,
                    vehicle=vehicle,
                    work_needed=work,
                    estimate_minutes=minutes,
                    promised_date=today + timedelta(days=promised) if promised else None,
                    status=job_status,
                    started=job_status == "in_progress",
                )
                if job_status == "waiting_parts":
                    job.parts.append(
                        Part(
                            garage_id=garage.id,
                            description="kit de embrague",
                            status="ordered",
                            expected_date=today + timedelta(days=2),
                        )
                    )
                session.add_all([vehicle, job])
            if paid_offset is not None:
                paid_on = today + timedelta(days=paid_offset - 30)
                session.add(
                    Payment(
                        garage_id=garage.id,
                        amount_eur=Decimal("116.16"),
                        method="bizum",
                        paid_on=paid_on,
                        new_paid_until=today + timedelta(days=paid_offset),
                    )
                )
            if cars:
                session.add_all(
                    [
                        Message(
                            garage_id=garage.id,
                            mechanic_id=mechanic.id,
                            direction=Direction.IN,
                            type=MessageType.AUDIO,
                            transcript="me han llegado las pastillas del golf y el clio "
                            "todavía no sé cuánto me va a llevar",
                            status=MessageStatus.DONE,
                            audio_seconds=14,
                            llm_input_tokens=1200,
                            llm_cache_read_tokens=3400,
                            llm_output_tokens=260,
                            created_at=now - timedelta(hours=3),
                            processed_at=now - timedelta(hours=3),
                        ),
                        Message(
                            garage_id=garage.id,
                            mechanic_id=mechanic.id,
                            direction=Direction.OUT,
                            type=MessageType.TEXT,
                            body="*Apuntado*\n• Golf azul · pastillas: ha llegado\n\n"
                            "Me falta el tiempo de: Clio blanco. ¿Cuánto calculas?",
                            status=MessageStatus.SENT,
                            created_at=now - timedelta(hours=3),
                            processed_at=now - timedelta(hours=3),
                        ),
                    ]
                )
            audit(session, None, "garage_created", garage, now - timedelta(days=95), number=number)
    print(f"Added {len(GARAGES)} demo garages.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
