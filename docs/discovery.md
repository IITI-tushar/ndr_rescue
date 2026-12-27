# Discovery note: Dellivery NDR Rescue pilot

**Sources:** the client brief (Ritu Malhotra, Head of Last-Mile Ops), the kick-off call (Ritu, Karan from TMS, Fatima from the NDR desk), probes of the TMS sandbox, and an analysis of 2,000 NDR events and 300 sample conversations.

## 1. Users and stakeholders
| Who | Need | What they touch |
|---|---|---|
| **Customer** (COD buyer) | Get the parcel, or end it quickly, in their own language | WhatsApp-style chat, and one call if they stay silent |
| **NDR desk agent** (40 people, Gurugram) | Spend their time only on the cases that need a human | Ops console: queue, conversation, takeover |
| **Desk lead** (Fatima) | Handle abusive or confused customers, keep the queue moving | Console filters, handoff queue |
| **Ops head** (Ritu) | Lower RTO, keep brands, know the ₹ cost | Metrics view |
| **TMS team** (Karan) | No load spikes, no duplicate writes | Rate-limited, idempotent API client |
| **Brands** (2,000 D2C) | No unauthorised promises, their own tone | Per-brand config |
| **Couriers** | One correct run sheet. A double booking gets them penalised. | Downstream of the TMS write-back |

## 2. Today's process
1. The courier marks an NDR in the TMS.
2. An export lands in a spreadsheet.
3. Desk agents phone customers. They reach about 35%, often after the shipment is already marked for return.
4. Outcomes are keyed into the TMS by hand.

**Pain points**
- It's slow, so the customer has gone cold.
- It's voice-only, and there's no language matching.
- There's no audit trail.
- Promises are made ad hoc. A 10% discount last year got billed back to Dellivery.
- A vendor that retried a reschedule double-booked a courier.

## 3. What we learned from the data
- **Failure reasons:** customer not reachable 38%, address issue 23%, future delivery requested 14%, refused 13%, COD not ready 12%.
- **Remarks change the opener:** the courier remark splits refusals into "refused at door" and "says not ordered", and address issues into "house number", "landmark" and "pincode mismatch".
- **Language:** 31% of events have no preferred language, so we infer it from the city (Chennai and Coimbatore → Tamil). After that, the bot mirrors whatever the customer writes in: Hinglish (Roman script), Hindi (Devanagari), Tamil script, or English.
- **The reason code doesn't decide the outcome.** "Not reachable" customers reschedule, but they also ask off-topic questions, get abusive, opt out, or go silent.
- **Every write is confirmed first:** the customer gives the details, the bot reads them back, the customer confirms. About 1 in 5 address fixes starts with a wrong 5-digit pincode.
- **TMS behaviour:**
  - 30 requests per minute per key, random 500s, and pages of 50.
  - A reused Idempotency-Key replays the *first* response, even if the body changed.
  - An address update doesn't schedule a re-attempt.
  - Re-attempts must fall between today and 3 days ahead (IST), never on a Sunday.

## 4. Success metrics
| Metric | Baseline | Pilot target (4 weeks) | How we measure |
|---|---|---|---|
| **RTO rate, pilot brands** (north star) | 31% | **< 24%** | TMS final status. Compared with a **10% desk-only holdout**, so seasonality isn't credited to the bot. |
| Re-attempt success | n/a | **> 70%** | Delivered ÷ re-attempts we scheduled |
| Median time to resolve | hours to days | **< 2 h** | From NDR `attempted_at` to the outcome being written to the TMS |
| Contact within 30 min | ~0% | **> 95%** | From NDR to the first message |
| Rescue rate | ~35% reached | Report by reason and language | (re-attempt + address fix + prepaid) ÷ contacted |
| Cost per rescued shipment | n/a | **< ₹10** | (LLM + channel + infra) ÷ rescued |
| **Guardrails** | | wrong-write rate < 1%, opt-out < 5%, zero double bookings, zero promises | Ops corrections, TMS timeline audit, promise-filter hits |

## 5. Scope
**In scope (pilot)**
- NDR intake (polling plus webhook) and the conversation agent in 4 languages.
- Outcomes: re-attempt slot, corrected address (with pincode check and landmark), switch to prepaid (the TMS sends the payment link), RTO confirmation, STOP opt-out.
- One reminder, one call (it rings on the chat page in the pilot), then a handoff to ops.
- Idempotent TMS write-back and a full per-shipment timeline.
- Ops console with takeover and metrics.
- Per-brand tone and allowed actions.
- An eval harness covering the 300 sample conversations.

**Out of scope (explicit)**
- A production WhatsApp Business account or phone line (we use a web chat with the same flow).
- Collecting payments ourselves.
- Changes to the courier app.
- Pulling in actual delivery outcomes (needed for the re-attempt success metric; a week-2 integration).
- Multi-region or horizontal scaling (single process plus Postgres; Redis comes later).
- Refunds, discounts, or any pricing change. The bot never offers them.

## 6. Risks and mitigations
| Risk | Mitigation |
|---|---|
| **Wrong reschedule** (a misunderstood day) | The bot reads back the absolute date and weekday before writing. One re-attempt per NDR, and later changes go to a human. Every write is in the timeline. |
| **Double booking** from TMS flakiness | A deterministic idempotency key per intent, retries reuse it, and lost responses are verified by reading the shipment. A chaos test enforces this. |
| **Legal/PII** | Phones encrypted at rest and masked in logs. The LLM sees only masked text, never addresses. STOP is permanent (local registry plus the TMS opt-out). |
| **Unauthorised promises** | Replies come only from templates, and outbound messages pass a promise filter. It blocks what desk agents type too. |
| Language quality (Tamil, Hindi) | Short native-script templates that a native speaker signs off before launch, and the bot mirrors the customer's language |
| "Not ordered" misuse | Ask once (maybe a family member ordered it), then accept the RTO. We don't argue. |
| Spam perception and abuse | One reminder and one call at most, never at night. Abuse gets a polite close and a handoff. |
| TMS load | A client-side limiter keeps us under 30 per minute, and the poller only uses spare capacity |
