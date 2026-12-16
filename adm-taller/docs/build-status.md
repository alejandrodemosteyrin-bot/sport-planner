# Build status

Written December 16, 2026, at the end of the first build session. "Tested" below means
tested on this machine with stand-ins for WhatsApp, the Claude API and transcription.
**No part of ADM Taller has been run against a live outside service**, because no keys
or accounts were available.

Checks at the time of writing: 133 tests pass, type checks clean, lint clean, the
database migration applies, reverses and matches the models.

## Phases against the plan document

| Phase | Built | Exit criterion in the plan | Met? |
|---|---|---|---|
| 1. Foundation | App, database schema and migration, typed settings, JSON logs, Sentry hook, Dockerfile, docker-compose, CI workflow file | App deployed, health endpoint green, migrations run, CI green | **No.** Not deployed. The CI file does not run while the code sits in a subfolder of another repository. The Docker image has not been built |
| 2. Owner dashboard | Sign-in with password and authenticator code, lockout, garages list with payment state, add, edit, record payment, deactivate, reactivate, cancel, export, delete, health page, audit log | Owner can create, suspend and reactivate a test garage on their own domain; actions appear in the audit log | **Partly.** Works locally, in tests and in a real browser on this machine. Not on a domain |
| 3. WhatsApp in and out | Webhook with signature check, inbound text, audio, image and button messages, outbound text and templates, 24-hour window rule, suspended-garage gate | A test phone sends text and audio and gets a reply; a suspended garage gets the paused notice and no processing | **No.** Blocked by the Meta app, business verification, a phone number and template approval |
| 4. AI pipeline | Transcription adapters, context, Claude call with a fixed answer shape, validation, audit trail, confirmations, undo, clarifying questions, retries | 50 or more synthetic notes pass the agreed accuracy target | **No.** 60 notes and the scorer are ready (`admtaller run-evals`). The scorer passes its self-check. It has not been run against the model: blocked by an Anthropic API key |
| 5. Scheduling and plans | Calendar with national and regional holidays and the garage's own closed days, scheduling engine, plan on request and automatic, end-of-day check, parts confirmation, daylight-saving-safe send times | Unit tests for all scheduling cases; a simulated week with 20 jobs produces sensible plans the owner signs off | **Waiting for sign-off.** Tests pass. The week is in [simulated-week.md](simulated-week.md) |
| 6. Pilot | Nothing | A mechanic uses it daily for two weeks and agrees to pay | Not started |

## What is needed to go further

| Needed | Unblocks |
|---|---|
| Anthropic API key | Running the 60-note evaluation; any real reading of notes |
| Transcription provider and key (OpenAI or Deepgram) | Voice notes |
| Meta: business verification for ADM Business Consulting, a phone number, the app, five approved templates | Every real WhatsApp message. See [whatsapp-setup.md](whatsapp-setup.md) |
| Domain (admtaller.es or admtaller.com; neither is registered) and an EU host | Deployment, the webhook URL, the dashboard on the owner's domain |
| Sentry DSN (optional) | Error alerts |

## Decisions for the owner

1. **Plan on request or automatic.** The plan document says both: the user flows say
   the mechanic asks for the plan and for the end-of-day check; the morning-plan
   section, the templates and the phases describe automatic sends. Both are built.
   Each garage has two switches in the dashboard, off by default, so today the mechanic
   asks. Decide the default.
2. **Mid-day plans assume the last plan was followed.** Not in the plan document.
   Added after the simulated week showed false "at risk" warnings for cars the mechanic
   was working on but had not reported yet. The plan says so when it does this, and the
   records are not changed. Keep, or drop?
3. **Evaluation targets.** 95% car match, 90% of fields, zero inventions. These are a
   proposal, not measured against anything yet.
4. **Where the code lives.** It is in the `adm-taller/` folder of the sport-planner
   repository, on the branch `claude/dreamy-cray-thky0g`, because no new repository was
   requested. It can move to its own private repository; CI starts working when it does.
5. **Domain and host.** Still open.

## Where the build differs from the plan document

- **Queue.** The `messages` table is the queue; the worker polls it. No separate queue
  library. Fewer moving parts for one garage to a few hundred.
- **Model answer.** One structured answer with a list of actions, instead of one forced
  tool call per action. The current Sonnet model rejects forced tool calls.
- **Confirmations** are built by code from what was actually changed, not written by
  the model, so a confirmation can never claim something that was not saved.
- **Audio is never stored.** Only the transcript and Meta's media ID are kept. The plan
  said to keep audio for 30 days.
- **Automatic morning plan** goes as an ordinary message when the 24-hour window is
  open and as the template only when it is closed. The plan said always the template.
- **No daily health email.** The health page and Sentry cover it for now.
- **Costs** on the health page appear only after the owner enters unit prices. No
  price is built in, because none was verified.
- **Model and settings.** `claude-sonnet-5-5`, effort `medium`, with the API's
  refusal fallback switched on. All three are settings.
- **Scheduling rules** were changed after replaying the simulated week. The current
  rules are listed at the top of [simulated-week.md](simulated-week.md).

## Not verified

- Request shapes for Meta, OpenAI and Deepgram follow their public documentation and
  have never been sent to the real services.
- The Graph API version default (`v21.0`) is a placeholder to confirm.
- The Claude request was checked against a local stub (shape, headers, parsing), not
  the live API.
- How well the model reads real, noisy voice notes. The evaluation set is typed text.
- The Docker image and docker-compose file have not been built or run.
