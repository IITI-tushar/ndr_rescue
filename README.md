# Dellivery NDR Rescue

An AI agent that contacts customers on chat in their own language after a failed cash-on-delivery attempt (an NDR). It fixes what can be fixed (a new slot, a corrected address, paying online) and writes the outcome back to Dellivery's TMS. The design rules out double-booking a courier.

> Status: **Day 3 of 5**. The TMS integration, the conversation agent (4 languages), write-back with an outbox, the timeline, safety guards, the eval hooks and the eval harness are done. The ops console, customer chat page and NDR ingest come next.

## Feature status
| Area | Status |
|---|---|
| M1 Discovery note ([docs/discovery.md](docs/discovery.md)) | Draft done |
| M2 TMS client: rate limit, retries + backoff, pagination, idempotent writes | Done and tested (fake + chaos + live) |
| M3 Conversation agent: en / Hinglish / Hindi / Tamil, rules NLU + optional LLM classifier | Done |
| M4 Write-back + timeline: outbox before every write, verify on lost response, sweeper | Done |
| M5 Ops console | Day 4 |
| M6 Safety: PII masking (logs + LLM input), promise guard, STOP/opt-out | Done |
| G1 Eval harness: 300 samples + 88 edge cases, agent / hooks / live modes | Done |
| G2 Brand config | Day 5 (engine already supports per-brand allowed actions) |

## Eval results ([docs/eval_report.md](docs/eval_report.md))
Grading reads the **TMS state** a conversation leaves behind, not our database.
| Run | Result |
|---|---|
| 300 samples × 7 weekdays, in-process (`--mode agent`) | 2100/2100 |
| 88 edge cases × 7 weekdays (`--mode agent`) | 616/616 |
| samples + edge through the HTTP eval hooks on SQLite (`--mode hooks`) | 2632/2632 |
| first 14 samples, local app against the real sandbox (`--mode live`) | 14/14 |

## Eval hooks
With `EVAL_HOOKS_ENABLED=true` (404 otherwise):
```bash
curl -X POST $APP/api/eval/conversations -H 'content-type: application/json' \
     -d '{"awb":"DLV...","tms_api_key":"<key>"}'          # -> {"conversation_id","messages":[{"text"}]}
curl -X POST $APP/api/eval/conversations/<id>/messages -H 'content-type: application/json' \
     -d '{"text":"kal shaam"}'                             # -> {"messages":[{"text"}]}
```
Extras that do not change the contract: `GET /api/eval/conversations/<id>` (state, transcript, reply keys) and `POST .../tick` (first call sends the one reminder, the next hands the case to ops).

## How a conversation works
- **Rules first.** [app/agent/nlu.py](app/agent/nlu.py) reads intents, day/slot and the address deterministically; [app/agent/engine.py](app/agent/engine.py) is a pure state machine. Every customer-facing word is a reviewed template ([app/agent/templates.py](app/agent/templates.py)).
- **Confirm before write.** The bot proposes with the absolute date ("Thu, 24 Dec · evening (4–8 pm)") and writes only after "yes". It never guesses a day or a slot. A Sunday or out-of-window ask gets the nearest valid day proposed.
- **One write per action per NDR.** A change after a booking, or a reattempt after an RTO, goes to a human, so a courier is never double-booked.
- **Addresses.** 5-digit pincodes are rejected locally and never written; 6-digit ones are checked with the TMS; a city/pincode mismatch adds a warning line.
- **STOP** calls the TMS opt-out, confirms once, then the bot is silent. "stop wasting my time" is abuse (polite close, no write), not an opt-out.
- **No promises.** Discount/refund/free asks get a fixed reply offering a reattempt or a return. A guard blocks any outbound sentence that offers money off.
- **LLM fallback (optional, off by default).** Only for messages the rules could not place. Masked input, strict JSON label, the engine still chooses the template and still asks for confirmation. Every call is logged with tokens and ₹ cost.

## Write-back safety ([app/services/conversations.py](app/services/conversations.py))
- The outbox row (`tms_writes`, unique per idempotency key) is inserted **before** the first POST and marked `succeeded`, `verified`, `unknown` or `rejected`.
- An `unknown` write tells the customer it is being confirmed, flags the conversation for ops, and the background sweeper retries it with the **same** key.
- Every step lands in the per-shipment timeline (`events`): ingested, messages (masked previews), proposed, confirmed, write attempts, write result, reminder, handoff, opt-out.

## How the TMS client stays safe ([app/tms/client.py](app/tms/client.py))
- **Rate limit:** a sliding window per API key at 28 requests/min, under the TMS limit of 30. Priorities: writes > reads > the background poller, so polling can't starve a live conversation. A 429's `Retry-After` pauses that key.
- **Retries:** 5xx, 429 and network errors are retried with exponential backoff plus jitter, inside a 25 s deadline. 4xx errors (`BAD_DATE`, `NOT_SERVICEABLE`, ...) are never retried.
- **Pagination:** follows `next_page` until it's null.
- **Idempotency:** `Idempotency-Key = sha256(tenant, NDR, AWB, action, intent)`. It's deterministic, so a retry, a restart or a duplicate submit always reuses it.
  - The intent is part of the key because the TMS silently replays the *first* response for a reused key, even when the body differs.
- **Lost responses:** if a write's retries run out, the client reads the shipment. If the change is there, the write counts as verified. If not, it raises `TMSWriteUnknown` (with the key) for a later retry using the same key. It never retries with a new key.

## Run locally
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp .env.example .env            # fill in TMS_API_KEY; leave DATABASE_URL unset to use SQLite
.venv/bin/pytest                # unit, chaos, hooks and all 300 samples (offline, ~35 s)
.venv/bin/python -m evals.run --set all                 # samples + edge cases, every weekday
.venv/bin/python -m evals.run --set all --mode hooks    # same, through the HTTP eval hooks
.venv/bin/python -m evals.run --set samples --mode live --app-url http://localhost:8000 --limit 14  # real sandbox
.venv/bin/python -m scripts.tms_smoke         # live check against the TMS sandbox (~8 requests)
.venv/bin/uvicorn app.main:app --reload       # http://localhost:8000/healthz
.venv/bin/uvicorn --factory app.tms.fake:factory --port 8100   # offline fake TMS, key fk_local_dev_key
```

## Deploy (free tier)
- **Database:** Neon Postgres (`DATABASE_URL_UNPOOLED` is preferred; the app converts libpq URLs for asyncpg).
- **App:** Render free web service from [render.yaml](render.yaml) (Docker, health check `/livez`).
- **Keep-warm:** a cron-job.org ping of `/livez` every 10 minutes (Render's free service sleeps after ~15 idle minutes). `/livez` skips the database so Neon can still autosuspend and stay inside its free compute budget; `/healthz` is the DB-checking variant.

### Troubleshooting
- **`Temporary failure in name resolution` for `*.neon.tech` locally:** some ISP routers' DNS servers don't resolve Neon's compute hosts. Switch the machine's DNS to 1.1.1.1 or 8.8.8.8, or leave `DATABASE_URL` unset to develop on SQLite. Hosted deploys are unaffected.

## Repo map
```
app/agent/lang.py       language detection (script + Hinglish), digit normalisation, opener language
app/agent/nlu.py        intents, day/slot, address parsing (en / hinglish / hi / ta)
app/agent/templates.py  every customer-facing sentence, 4 languages
app/agent/engine.py     pure state machine: decide(ctx, nlu) -> replies + actions
app/agent/runner.py     runs the engine against the TMS (pincode checks, writes, failures)
app/agent/llm.py        optional masked LLM classifier fallback
app/services/conversations.py  persistence, outbox, timeline, opt-out registry, sweeper
app/api/eval.py         eval hooks
app/tms/client.py       TMS client (limiter, retry, pagination, idempotent writes, verify)
app/tms/fake.py         in-memory TMS fake with chaos controls (tests, offline dev)
app/safety.py           PII masking (logs, LLM input), promise guard
app/crypto.py           Fernet encryption for stored keys/phones, phone hash
evals/                  harness, 300 gold samples, 88 edge cases
tests/                  unit, engine, templates, chaos, hooks end to end, LLM fallback
docs/                   discovery note, eval report
```

## AI usage log
I designed and built this with an AI coding assistant. I reviewed every change and verified the behaviour against the live sandbox and the tests.
