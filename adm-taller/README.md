# ADM Taller

A WhatsApp assistant for small independent garages in Spain. The mechanic sends voice
notes or texts in Spanish about the cars in the garage. ADM Taller keeps a record per
car and sends back the day's work plan, a confirmation of what it wrote down, and a
short check at the end of the day. The mechanic has no app and no dashboard.

The owner of the service has a private dashboard at `/admin` to add garages, record
payments by hand, and deactivate garages that do not pay.

**Status: built and tested with stand-ins for every outside service. Nothing has been
run against the live WhatsApp, Anthropic or transcription APIs yet.** See
[docs/build-status.md](docs/build-status.md) for what is done, what is blocked, and on
what.

## What is in here

| Path | What it is |
|---|---|
| `src/admtaller/whatsapp/` | Webhook (signature check), inbound parsing, outbound messages, the five templates |
| `src/admtaller/transcription/` | Speech to text (OpenAI or Deepgram) |
| `src/admtaller/extraction/` | The Claude call that reads a note, the validation of its answer, and the code that applies it to the records |
| `src/admtaller/scheduler/` | Calendar (holidays, closures), the scheduling engine, and the plan built from the records |
| `src/admtaller/planner_messages/` | Every Spanish text the mechanic receives |
| `src/admtaller/worker/` | The background worker: processes messages, sends what is queued, scheduled sends |
| `src/admtaller/admin/` | The owner's dashboard |
| `src/admtaller/billing/` | Payment state: paid, due soon, grace, past grace |
| `src/admtaller/simulate.py` | The simulated week ([docs/simulated-week.md](docs/simulated-week.md)) |
| `src/admtaller/evaluation.py`, `evals/` | 60 synthetic notes and the scorer for the model's reading |
| `migrations/` | Database schema (Alembic) |
| `tests/` | 133 tests. No test touches an outside service |

## Setup

Requires Python 3.12 and PostgreSQL 16.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"
cp .env.example .env            # then fill in; see "Credentials" below

createdb admtaller_dev          # or use docker compose up db
.venv/bin/alembic upgrade head

# The owner account for the dashboard (asks for a password, 12 characters or more)
.venv/bin/admtaller create-admin --email you@example.com
```

Run the two processes:

```bash
.venv/bin/uvicorn admtaller.main:app --port 8000     # web: webhook + dashboard
.venv/bin/admtaller worker                           # background worker
```

For local use over plain HTTP set `ADMIN_SECURE_COOKIES=false`, then open
`http://127.0.0.1:8000/admin`. The first sign-in shows a QR code to add to an
authenticator app.

With Docker instead: `docker compose up --build`, then
`docker compose run --rm web alembic upgrade head`.

To look around with invented data: `.venv/bin/python scripts/seed_demo.py` adds seven
demo garages (it refuses to run in production).

## Commands

| Command | What it does |
|---|---|
| `admtaller create-admin --email …` | Creates the owner account. `--reset` sets a new password; `--reset-authenticator` also issues a new authenticator setup |
| `admtaller worker` | Runs the background worker |
| `admtaller print-templates` | Prints the five WhatsApp templates to register with Meta |
| `admtaller simulate-week` | Replays the simulated week and rewrites `docs/simulated-week.md` |
| `admtaller run-evals` | Scores the model on the 60 notes. Needs `ANTHROPIC_API_KEY`. `--self-check` needs no key and tests only the harness |
| `admtaller purge-cancelled` | Erases garages cancelled more than 90 days ago (the worker also does this daily) |

## Tests

```bash
createdb admtaller_test
.venv/bin/python -m pytest tests -q
.venv/bin/ruff check src tests scripts
.venv/bin/mypy
```

Tests need a PostgreSQL database (`TEST_DATABASE_URL`, default
`postgresql+psycopg://postgres:postgres@127.0.0.1:5432/admtaller_test`). Each test runs
in a transaction that is rolled back. WhatsApp, the Claude API and transcription are
replaced by stand-ins in every test; no key is needed or used.

## Credentials

Set in `.env` (never committed). `.env.example` lists every name.

| What | Variables | Needed for |
|---|---|---|
| Anthropic API key | `ANTHROPIC_API_KEY` | Reading the mechanic's notes |
| Transcription key | `TRANSCRIPTION_PROVIDER` plus `OPENAI_API_KEY` or `DEEPGRAM_API_KEY` | Voice notes |
| Meta WhatsApp Cloud API | `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_MODE=live` | Sending and receiving. See [docs/whatsapp-setup.md](docs/whatsapp-setup.md) |
| Secret key | `SECRET_KEY` | Required in production; the app refuses to start with the development default |
| Sentry | `SENTRY_DSN` | Optional error tracking |

With `WHATSAPP_MODE=log` (the default) nothing is sent: outbound messages are written
to the log.

## How a message is handled

1. Meta posts the message to `/webhooks/whatsapp`. The signature is checked, the
   message is stored, and Meta gets its answer at once. Unknown numbers are stored and
   never answered. A suspended garage gets one "paused" notice per day and its messages
   are held, not processed.
2. The worker picks the message up. Audio is transcribed; the audio itself is never
   stored. "plan", "repaso" and "deshacer" are answered without the model.
3. Anything else goes to Claude with the garage's open cars and the last messages. The
   answer is a list of actions in a fixed shape.
4. Every action is validated in code. If the car is not clear, nothing is changed and
   the mechanic is asked which car. Times, dates and plates are never filled in unless
   the note gave them.
5. The changes are written with an audit trail (so "deshacer" can reverse them), and
   the mechanic gets a confirmation built by code from what was actually changed.

## The plan

The rules are listed at the top of [docs/simulated-week.md](docs/simulated-week.md),
with a full week of plans to read. The weights are in the `settings` table under
`scheduler_weights` and can be tuned without a deploy.

By default the mechanic asks for the plan ("plan") and for the end-of-day check
("repaso"). Each garage can be switched to automatic sends from its page in the
dashboard.

## Deployment

Not deployed. What a deployment needs:

- An EU host that runs two processes from the same image (`Dockerfile`): web and worker.
- PostgreSQL 16 with daily backups.
- HTTPS on the owner's domain. The webhook URL is `https://<domain>/webhooks/whatsapp`
  and the dashboard is `https://<domain>/admin`.
- `APP_ENV=production`, a real `SECRET_KEY`, and `alembic upgrade head` on each release.

## Limitations

- Nothing has been checked against live services. The request shapes for Meta,
  OpenAI and Deepgram follow their public documentation as of writing and are untested.
  The Graph API version (`WHATSAPP_GRAPH_VERSION`) must be confirmed when the Meta app
  is created.
- The model's accuracy on real voice notes is unknown. The evaluation set is synthetic
  text; it does not include audio.
- One user per garage, plans by car. Assigning mechanics to cars is a later phase.
- Payments are recorded by hand. There is no card billing.
- Images are stored as a reference to Meta's media; they are not read.
- The health page shows costs only after the owner enters unit prices. No price is
  built in.
- There is no daily health email. Failures are on the dashboard's health page and in
  Sentry if configured.
