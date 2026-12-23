# Dellivery NDR Rescue

An AI agent that contacts customers on chat in their own language after a failed cash-on-delivery attempt (an NDR). It fixes what can be fixed (a new slot, a corrected address, paying online) and writes the outcome back to Dellivery's TMS. The design rules out double-booking a courier.

> Status: **Day 1 of 5**. The TMS integration, schema, deployment setup and discovery note are done. The agent, eval hooks and ops console come next.

## Feature status
| Area | Status |
|---|---|
| M1 Discovery note ([docs/discovery.md](docs/discovery.md)) | Draft done |
| M2 TMS client: rate limit, retries + backoff, pagination, idempotent writes | Done and tested (fake + chaos + live smoke) |
| M3 Conversation agent | Day 2 |
| M4 Write-back + timeline | Schema done; service on day 3 |
| M5 Ops console | Day 4 |
| M6 Safety | PII log masking done; promise filter and STOP on day 3 |
| G1 Eval harness / G2 brand config | Days 2 and 5 |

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
.venv/bin/pytest                # unit + chaos tests (offline, ~1 s)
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
app/tms/client.py   TMS client (limiter, retry, pagination, idempotent writes, verify)
app/tms/fake.py     in-memory TMS fake with chaos controls (tests, offline dev)
app/db.py           schema: tenants, ndrs, conversations, messages, events, tms_writes, opt_outs, llm_calls
app/safety.py       PII masking (logs; later LLM prompts)
app/main.py         FastAPI app (health now; eval hooks, chat, console next)
tests/              limiter, client, chaos (no double booking), app + masking
docs/discovery.md   M1 discovery note
```

## AI usage log
I designed and built this with an AI coding assistant. I reviewed every change and verified the behaviour against the live sandbox and the tests.
