# Architecture

One Python process (FastAPI), one Postgres database, plain HTML pages. This note covers how the parts fit, how a write stays single, what happens when things fail, and what was traded away.

```mermaid
flowchart LR
  TMS[(Dellivery TMS)]
  subgraph app [One FastAPI process]
    ING[Intake<br>poll + webhook hint]
    CONV[Conversation service<br>lock, storage, timeline, outbox]
    AGENT[Agent<br>rules → engine → templates]
    TIMER[Timers<br>reminder → call → desk]
    CLIENT[TMS client<br>limiter, retry, idempotency]
    DESK[Ops desk<br>takeover, actions, metrics]
  end
  LLM[LLM classifier<br>masked text, label only]
  DB[(Postgres)]
  CUST[Customer's chat page<br>and call]
  EVAL[Eval hooks]
  OPS[Ops console]

  TMS --> ING --> CONV
  CUST <--> CONV
  EVAL <--> CONV
  TIMER --> CONV
  CONV <--> AGENT
  AGENT -.->|only if the rules find nothing| LLM
  OPS <--> DESK --> CONV
  CONV --> CLIENT <--> TMS
  CONV <--> DB
```

## One customer message
1. The chat's lock is taken, so two messages to one chat never overlap.
2. The rules read the text: intent, day, slot, address ([nlu.py](app/agent/nlu.py)). If they find nothing, a language model may label the masked text. It never writes a reply, and its label alone never changes a delivery.
3. The engine ([engine.py](app/agent/engine.py)) decides: next state, which replies, which writes. It is a pure function with no I/O, so every rule can be tested and replayed.
4. A write happens only after the customer said yes to a question that names the exact date or address.
5. The reply is a reviewed template, checked by the promise guard.
6. The messages, the timeline and the new state are stored in one transaction. If a person took over meanwhile, the reply is held back.

A key pressed on a call enters at step 3, because its meaning is known. Staff actions use step 4's write path.

## How a write stays single
- **One key per intent.** `Idempotency-Key = sha256(tenant, NDR, AWB, action, intent)`. A retry, a restart or a double click produces the same key. The TMS replays its first answer for a reused key *even if the body changed*, so the intent has to be part of the key.
- **Written down first.** The row in `tms_writes` is stored before the first request, so a crash cannot lose track of a write.
- **A lost answer is looked up.** When the retries run out, the client reads the shipment. If the change is there, the write counts as done. If not, it stays `unknown`, the desk sees it, and a sweeper retries with the **same** key.
- **One write per action per delivery.** A second request goes to a person. The desk can override with a reason, which is logged and gets its own key.

## Data
| Table | Holds |
|---|---|
| `tenants` | one row per TMS key: its fingerprint and the encrypted key |
| `ndrs` | failed deliveries. Phone encrypted, hashed and masked, never raw |
| `conversations` | state, language, open proposal, the engine's memory, takeover flag |
| `messages` | the chat |
| `events` | our part of the timeline. Previews are masked |
| `tms_writes` | the outbox: key, intent, status, number of tries |
| `opt_outs` | hashes of phones that said STOP |
| `llm_calls` | tokens, cost, latency. No text |

## When things fail
| What | What happens |
|---|---|
| TMS answers 500, times out or says 429 | Retry with backoff and jitter, up to 25 s. A `Retry-After` pauses that key |
| A write lands but its answer is lost | Same key again, then a look at the shipment. Never a second booking |
| The TMS stays down | The customer hears that it is being confirmed, the desk gets the case, the sweeper keeps trying |
| The TMS drops a webhook | The poller finds the NDR, normally within 2 to 4 minutes |
| Webhook and poller see the same NDR | The first message is claimed in the database, so it goes out once |
| The app restarts | Timers and unconfirmed writes are worked out from the database again |
| The language model is slow, wrong or out of quota | The customer gets a clarifying question |
| A person takes over during a bot reply | The reply is dropped and logged. A booking the customer confirmed still counts |
| STOP, but the TMS does not confirm it | The customer is opted out on our side at once, and the desk checks the TMS |

## Choices and what they cost
| Choice | Why | Cost |
|---|---|---|
| Rules first, language model second | Repeatable, free and fast. Every booking can be explained | New phrasings need a rule or a label |
| Templates only | No invented promises, and legal can read every sentence | Replies are less varied, and only in four languages |
| Always ask before a write | A wrong day costs more than one more message | One extra turn |
| Rate limiter, locks and timers in memory | No Redis, no queue, nothing else to run | **One process only.** Two would need a shared limiter and locks |
| Pages poll every 3 s | Works everywhere and needs no build step | Up to 3 s delay |
| Only NDRs under 24 h old are messaged | A message about last week's delivery reads as spam | Older ones wait for the desk |
| One shared console password | Enough for a pilot demo | No record of *which* agent acted. Needs single sign-on before a rollout |
| Brand rules in a file | Reviewed like code, and a mistake fails the tests | A change needs a deploy |
| The call rings in the browser | Shows the whole flow without a phone contract or dialling strangers | Reaches only customers who have the page open |

## Before a real rollout
1. WhatsApp Business and a phone line in place of the web page.
2. Delivery results from the TMS. Without them we measure "rescued" (a confirmed new plan), not "delivered".
3. Personal logins for the desk.
4. A retention period for messages and addresses, agreed with legal.
5. A shared limiter and locks, once one process is not enough.
