## Try it live
- Demo: https://ndr-rescue-umab.onrender.com/demo
- Console: https://ndr-rescue-umab.onrender.com/console
- Password: `ops_password_long_random_string_here_replace_this_with_a_secure_password`

This is a shared demo login, public on purpose for reviewers. It only opens TMS sandbox data and will be changed after the review.

# Dellivery NDR Rescue

An AI agent that contacts customers on chat in their own language after a failed cash-on-delivery attempt (an NDR). It fixes what can be fixed (a new slot, a corrected address, paying online) and writes the outcome back to Dellivery's TMS. The design rules out double-booking a courier.

> Status: everything in the brief is built (M1–M6, G1, G2) and so are the bonus features. How it fits together, and why: [ARCHITECTURE.md](ARCHITECTURE.md).

## Feature status
| Area | Status |
|---|---|
| M1 Discovery note ([docs/discovery.md](docs/discovery.md)) | Done |
| M2 TMS client: rate limit, retries + backoff, pagination, idempotent writes | Done and tested (fake + chaos + live) |
| M3 Conversation agent: en / Hinglish / Hindi / Tamil, rules NLU + LLM classifier for what the rules miss | Done |
| M4 Write-back + timeline: outbox before every write, verify on lost response, sweeper | Done |
| M5 Ops console: login, live list, filters, chat + merged timeline, human takeover, manual actions, metrics | Done |
| M6 Safety: PII masking (logs + LLM input), promise guard, STOP/opt-out | Done |
| G1 Eval harness: 300 samples + 91 edge cases + 24 LLM cases, agent / hooks / live modes; ₹ per rescue on the metrics page | Done |
| G2 Brand config: tone, allowed actions, languages, support contact ([app/brands.yaml](app/brands.yaml)) | Done |
| Bonus: replies in Hindi and Tamil script | Done |
| Bonus: pincode serviceability check before an address is written | Done |
| Bonus: a call to customers who do not reply | Done, as a call in the browser. No phone line is connected |

## Eval results ([docs/eval_report.md](docs/eval_report.md))
Grading reads the **TMS state** a conversation leaves behind, not our database.
| Run | Result |
|---|---|
| 300 samples × 7 weekdays, in-process (`--mode agent`) | 2100/2100 |
| 91 edge cases × 7 weekdays (`--mode agent`) | 637/637 |
| samples + edge × 7 weekdays through the HTTP eval hooks on SQLite (`--mode hooks`) | 2737/2737 |
| 24 phrasings the rules miss (`--set llm`), rules alone | 0/24 |
| the same 24 with the real Groq models (prompt tuned on this set; about 9 in 10 on unseen messages for the first model) | 24/24 |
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
- **LLM fallback (on when `GROQ_API_KEY` is set).** Only for messages the rules could not place: new phrasings, and languages such as Telugu, Kannada, Bengali or Marathi (understood, but answered in the conversation's current language, since replies are templates). It returns a strict JSON label; the engine still picks the template.
  - **Privacy:** names and contact details are masked. Text that looks like an address or carries a long number is not sent at all.
  - **Safety:** a label alone never writes to the TMS. Bookings and returns still need the customer's own "yes", and "abuse" or "opt-out" labels go to a person. A typed STOP is handled by the rules, at once.
  - **Free-tier limits** (Groq: 10 requests/min and 100/day per model): three models are tried in order, about 300 calls a day. Repeated phrases come from an in-memory cache, one conversation gets at most 5 calls, and when quota runs out the customer gets the clarifying question.
  - Every call is logged with tokens and ₹ cost.

## Write-back safety ([app/services/conversations.py](app/services/conversations.py))
- The outbox row (`tms_writes`, unique per idempotency key) is inserted **before** the first POST and marked `succeeded`, `verified`, `unknown` or `rejected`.
- An `unknown` write tells the customer it is being confirmed, flags the conversation for ops, and the background sweeper retries it with the **same** key.
- Every step lands in the per-shipment timeline (`events`): ingested, messages (masked previews), proposed, confirmed, write attempts, write result, reminder, handoff, opt-out.

## Live intake and reminders ([app/services/ingest.py](app/services/ingest.py), `SCHEDULER_ENABLED=true`)
- **Poll plus webhook.** New NDRs land on the last page of the TMS list, so a normal poll is 2 calls instead of 40+. The webhook only makes it faster: it is unsigned and drops events, so we take the AWB from it and read the NDR from the TMS.
- **Only fresh NDRs are messaged** (failed in the last 24 h). Older ones are stored as `backlog` for the desk.
- **One first message per NDR**, claimed in the same transaction that creates the conversation, even if webhook and poller see it together.
- **One reminder** after 15 minutes of silence, one call 30 minutes later, and a handoff to the desk if nobody picks up within a minute. A reply resets the clock; there is never a second reminder or a second call.
- Only the `TMS_API_KEY` tenant is polled. Eval-hook conversations have no timers, so a slow test is never handed off.

## The call ([app/services/voice.py](app/services/voice.py), `VOICE_CALL_ENABLED`)
- **It rings on the customer's chat page** and the browser speaks (Hindi and Tamil need a voice installed on the computer; the text is always shown). There is no phone line in the pilot, and the app never dials a number from the sandbox, because it could belong to a real person.
- **Keys:** 1 to 4 book morning or evening of the next two delivery days, 8 returns the order, 9 asks for a person. The slot is read back and needs a second key before anything is written.
- **A key press is a chat message with a known meaning.** It uses the same engine, one-write rule, outbox and timeline. A double click cannot confirm a question that was not read out yet.
- One call per chat, only from 9 am to 9 pm IST. Never for eval-hook chats.
- **To connect a real phone line,** a provider's webhook has to say the sentences and pass on the keys that `answer` and `press` return.

## Brand rules ([app/brands.yaml](app/brands.yaml), [app/brands.py](app/brands.py))
- Each brand can set its tone (friendly or formal), what the bot may do by itself, its languages and its support contact. What it leaves out comes from the defaults. A mistake in the file fails the tests and stops the app at startup.
- **A switched-off action is never offered.** If the customer asks for it anyway, the case goes to the desk. A new slot and an address fix cannot be switched off, because every first message asks for one of them.
- **A language the brand does not offer** is still understood, and answered in the closest one.
- The client named no limits, so no real brand has any. `Strict Demo Brand` on `/demo` shows them.

## Ops console ([app/services/console.py](app/services/console.py), [app/api/ops.py](app/api/ops.py), `/console`)
- **Login:** one shared password (`OPS_PASSWORD`; without it the console is off) and a signed cookie that lasts 12 hours. Changing the password ends every session. Wrong passwords are limited to 5 per address and 30 overall in 5 minutes. The overall limit matters because an address can be faked; when it trips, nobody can log in for a few minutes, but open sessions keep working.
- **List:** every NDR, with or without a chat. Those that need a person come first, then live chats, then the backlog. Filters: status, reason, brand, language, outcome, and AWB search.
- **One shipment:** the chat, a shipment card, and our events merged with the TMS's own timeline. The TMS is read in the background at the lowest priority and cached for 60 s, so the page never waits for it and never slows down a customer's chat.
- **Accounts stay apart:** the list shows one TMS key at a time, so eval-hook chats never mix with live ones.
- **Privacy:** phone numbers are masked on the server, including ones a customer types into the chat. Customer text is only ever added as text, and a content security policy blocks inline scripts.
- The page refreshes every 3 s and stops while its tab is hidden, so the database can sleep.

## Human takeover ([app/services/desk.py](app/services/desk.py))
- **Take over** silences the bot at once, even in the middle of a bot turn: the reply it was preparing is dropped and logged as held back. If the customer had already confirmed a booking, that booking still counts and shows in the timeline. The customer's messages keep arriving.
- **On a backlog row** the same button opens an empty chat, so the desk writes first.
- **Give back to bot** drops the bot's old proposal, so a later "yes" cannot book it. If the customer then stays silent for 30 minutes, the case returns to the desk. **Close case** takes it off the attention list; it returns if the customer writes again.
- **Reschedule, fix address, send payment link, return order** use the bot's own write path (outbox, idempotency keys, retries). The customer gets the confirmation in their language.
- **One write per action still holds.** A double click books once. A second booking needs a reason, which is logged, and gets its own idempotency key: with the old key the TMS would replay its first answer and change nothing. An unconfirmed write that the desk replaces is never retried.
- **STOP works during a takeover too,** and nobody can message that customer afterwards. It counts even if the TMS does not confirm the opt-out.
- **Staff cannot promise refunds or discounts either.** The message is refused with the sentence that caused it; there is no override.

## Metrics ([app/services/metrics.py](app/services/metrics.py), `/console/metrics`)
Filters: account, day the delivery failed (IST), reason, brand, language. Everything is counted per failed delivery.

| Number | Meaning |
|---|---|
| Contacted | a first message went out |
| Replied | the customer wrote back |
| **Rescued %** | contacted deliveries with a new slot, a corrected address or a payment link **confirmed by the TMS**, and no return confirmed after it. It does not mean delivered: the TMS sandbox has no delivery result. |
| Resolved | rescued, returned, opted out or closed |
| Time to resolve | median, and the time 9 in 10 stay under, from the failed attempt to the first outcome |
| Contacted within 30 min | from the failed attempt to the first message, as a share of those contacted |
| Cost per rescue | (messages sent × `WHATSAPP_INR_PER_MSG` + language model cost) ÷ rescued. Hosting is not included. |

- Every message is counted as billed, although WhatsApp may give some free. The default of ₹0.145 is a provider's price for a utility message in India. Meta's own rate was reported as ₹0.115 plus 18% GST (about ₹0.136) in December 2026, so the default is slightly too high rather than too low. The pilot's web chat itself costs nothing.
- Eval runs on the live key are left out. An unconfirmed TMS write counts as "with the desk" until it is confirmed.

## Demo ([app/services/demo.py](app/services/demo.py), `/demo`)
- **Start a chat:** pick a reason, a language and, if you like, a brand with its own rules. The app creates a failed delivery in the real TMS sandbox and shows the customer's chat and the desk side by side. Needs the console login.
- **Customer stays silent** skips the wait: the first click sends the one reminder, the second lets the call ring, the third hands the case to the desk.
- **Simulate 20 customers** replays sample conversations through the same code, in a few minutes. They never use the language model's free quota.
- Demo chats and simulated customers each get a TMS account of their own, created on first use. They never appear in the live list or numbers, and do not use up the live account's rate limit. In the console and the metrics, pick them under Account.

## Customer chat ([app/api/chat.py](app/api/chat.py), `/chat/{token}`)
A WhatsApp-style page behind an unguessable link, in the customer's language. It shows only the chat, the brand and the item. A chat accepts 15 messages a minute. The console shows the link under "Customer's page", because the pilot has no real WhatsApp to deliver it.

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
.venv/bin/pytest                # unit, chaos, hooks and all 300 samples (offline, a minute or two)
.venv/bin/python -m evals.run --set all                 # samples + edge cases, every weekday
.venv/bin/python -m evals.run --set all --mode hooks    # same, through the HTTP eval hooks
.venv/bin/python -m evals.run --set samples --mode live --app-url http://localhost:8000 --limit 14  # real sandbox
.venv/bin/python -m scripts.deploy_check https://your-app.onrender.com  # after a deploy: login, demo, call, metrics, webhook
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
app/agent/llm.py        masked LLM classifier fallback, cache and quota
app/services/conversations.py  persistence, outbox, timeline, opt-out registry, sweeper
app/services/ingest.py  live intake: poller, webhook hints, first contact
app/services/scheduler.py  no-reply timers: one reminder, one call, then handoff
app/services/voice.py   the call: what it says, which keys work
app/brands.yaml         per-brand rules, read by app/brands.py
app/services/console.py  ops console queries, cached TMS shipment reads
app/services/desk.py    human takeover, staff messages, manual actions
app/services/metrics.py  the numbers on the metrics page
app/services/demo.py    demo chats and simulated customers
app/api/eval.py         eval hooks
app/api/ops.py          ops console login, pages, data and desk actions
app/api/chat.py         customer chat page and its API
app/api/webhooks.py     TMS webhook receiver
app/web/                console and customer pages, plain JS and CSS (no build step)
app/tms/client.py       TMS client (limiter, retry, pagination, idempotent writes, verify)
app/tms/fake.py         in-memory TMS fake with chaos controls (tests, offline dev)
app/safety.py           PII masking (logs, LLM input), promise guard
app/crypto.py           Fernet encryption for stored keys/phones, phone hash
evals/                  harness, 300 gold samples, 91 edge cases, 24 LLM cases
tests/                  unit, engine, templates, chaos, hooks end to end, LLM fallback, intake, console, desk, metrics, demo, call, brands
docs/                   discovery note, eval report
```

## AI usage log
I designed and built this with an AI coding assistant. I reviewed every change and verified the behaviour against the live sandbox and the tests.
