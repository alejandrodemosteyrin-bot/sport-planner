"""Command line: `admtaller <command>`."""

from __future__ import annotations

import argparse
import getpass
import os
import sys

from sqlalchemy import select

from admtaller.config import get_settings
from admtaller.db import session_scope
from admtaller.log import configure_logging


def _create_admin(args: argparse.Namespace) -> int:
    from admtaller.admin import security
    from admtaller.models import AdminUser

    password = os.environ.get("ADMIN_PASSWORD") or getpass.getpass("Password (12+ characters): ")
    if not os.environ.get("ADMIN_PASSWORD") and password != getpass.getpass("Repeat password: "):
        print("The passwords do not match.", file=sys.stderr)
        return 1
    with session_scope() as session:
        email = args.email.strip().lower()
        existing = session.scalars(select(AdminUser).where(AdminUser.email == email)).one_or_none()
        try:
            if existing is not None and not args.reset:
                print(
                    "That admin already exists. Use --reset to set a new password.", file=sys.stderr
                )
                return 1
            if existing is not None:
                existing.password_hash = security.hash_password(password)
                existing.failed_logins, existing.locked_until = 0, None
                if args.reset_authenticator:
                    import pyotp

                    existing.totp_secret = pyotp.random_base32()
                    existing.totp_confirmed, existing.last_totp_step = False, None
                print(f"Password updated for {email}.")
            else:
                security.create_admin(session, email, password)
                print(f"Admin {email} created. The authenticator app is set up at first sign-in.")
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    return 0


def _worker(_args: argparse.Namespace) -> int:
    from admtaller.worker.runner import run_forever

    run_forever()
    return 0


def _purge(_args: argparse.Namespace) -> int:
    from admtaller.admin.garages import purge_cancelled
    from admtaller.models import utcnow

    with session_scope() as session:
        count = purge_cancelled(session, utcnow(), get_settings().cancelled_retention_days)
    print(f"Deleted {count} cancelled garage(s) past the retention period.")
    return 0


def _print_templates(_args: argparse.Namespace) -> int:
    from admtaller.whatsapp.templates import TEMPLATES

    lang = get_settings().whatsapp_template_lang
    for template in TEMPLATES.values():
        print(f"Name:      {template.name}")
        print(f"Category:  {template.category}    Language: {lang}")
        print(f"Purpose:   {template.purpose}")
        print(f"Body:      {template.body}")
        print(f"Examples:  {', '.join(template.example)}")
        if template.button_text:
            print(f'Button:    quick reply "{template.button_text}"')
        print()
    return 0


def _simulate(args: argparse.Namespace) -> int:
    from admtaller.simulate import run_simulated_week

    print(run_simulated_week(args.output))
    return 0


def _run_evals(args: argparse.Namespace) -> int:
    from datetime import date
    from pathlib import Path

    from admtaller.evaluation import render_report, run_evals
    from admtaller.extraction.client import ClaudeExtractor

    settings = get_settings()
    extractor = None
    if not args.self_check:
        if not settings.anthropic_api_key:
            print("ANTHROPIC_API_KEY is not set. Set it, or use --self-check.", file=sys.stderr)
            return 2
        extractor = ClaudeExtractor(settings)
    report = run_evals(args.cases, extractor=extractor, limit=args.limit, settings=settings)
    text = render_report(report, date.today())
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    Path(args.output).write_text(text, encoding="utf-8")
    print(
        f"{len(report.results)} notes. Car match {report.car_match:.1%}, "
        f"fields {report.field_accuracy:.1%}, inventions {report.inventions}. "
        f"Report: {args.output}"
    )
    return 0 if report.meets_targets else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="admtaller", description="ADM Taller administration.")
    commands = parser.add_subparsers(dest="command", required=True)

    create = commands.add_parser("create-admin", help="Create the dashboard owner account.")
    create.add_argument("--email", required=True)
    create.add_argument("--reset", action="store_true", help="Set a new password.")
    create.add_argument(
        "--reset-authenticator", action="store_true", help="With --reset: new authenticator setup."
    )
    create.set_defaults(func=_create_admin)

    commands.add_parser("worker", help="Run the background worker.").set_defaults(func=_worker)
    commands.add_parser(
        "purge-cancelled", help="Delete garages cancelled past the retention period."
    ).set_defaults(func=_purge)
    commands.add_parser(
        "print-templates", help="Print the WhatsApp templates to register with Meta."
    ).set_defaults(func=_print_templates)
    simulate = commands.add_parser(
        "simulate-week", help="Run the simulated week with 20 cars and write the report."
    )
    simulate.add_argument("--output", default="docs/simulated-week.md")
    simulate.set_defaults(func=_simulate)

    evals = commands.add_parser(
        "run-evals", help="Score the model on the synthetic notes (needs ANTHROPIC_API_KEY)."
    )
    evals.add_argument("--cases", default="evals", help="Folder with garage.json and cases.jsonl.")
    evals.add_argument("--output", default="evals/results.md")
    evals.add_argument("--limit", type=int, default=None, help="Only the first N notes.")
    evals.add_argument(
        "--self-check",
        action="store_true",
        help="Feed the expected answers back in instead of calling the model. No key needed.",
    )
    evals.set_defaults(func=_run_evals)

    args = parser.parse_args(argv)
    configure_logging(get_settings().log_level)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
