"use strict";
/* Ops console. Everything on screen is built with h() (dom.js), which only ever creates text nodes from data, so
   whatever a customer types is shown as text. Never use innerHTML here (a test checks). */

const POLL_MS = 3000;
const FILTERS_EVERY = 20; // polls between refreshes of the filter options

const STATES = [
  ["", "All shipments"],
  ["attention", "Needs attention"],
  null,
  ["AWAIT_INFO", "In conversation"],
  ["AWAIT_CONFIRM", "Waiting for a yes"],
  ["HANDOFF", "With the desk"],
  ["HUMAN", "Taken over"],
  null,
  ["RESOLVED", "Resolved"],
  ["CLOSED", "Closed"],
  ["OPTED_OUT", "Opted out"],
  null,
  ["new", "Message queued"],
  ["backlog", "Backlog"],
  ["SUPPRESSED", "Already settled"],
  ["failed", "Gone from the TMS"],
];
const STATE_LABEL = {
  AWAIT_INFO: "In conversation", AWAIT_CONFIRM: "Waiting for a yes", HANDOFF: "With the desk", HUMAN: "Taken over",
  RESOLVED: "Resolved", CLOSED: "Closed", OPTED_OUT: "Opted out", SUPPRESSED: "Already settled", new: "Message queued",
  backlog: "Backlog", failed: "Gone from the TMS",
};
const OUTCOME = {
  reattempt: "New attempt booked", address: "Address updated", address_update: "Address updated",
  prepaid: "Payment link sent", rto: "Return confirmed", opt_out: "Opted out",
};
const OUTCOME_ASK = { reattempt: "reschedule", address: "new address", prepaid: "payment link", rto: "return to seller" };
const ATTENTION = {
  no_reply: "No reply to the reminder", abusive: "Abusive message", customer_asked_human: "Asked for a person",
  pincode_failures: "Pincode failed twice", write_unknown: "TMS write not confirmed", write_failed: "TMS write failed",
  rto_after_reattempt: "Wants a return after booking", reattempt_after_rto: "Wants delivery after a return",
  "action_not_allowed:prepaid": "Wants to pay online, the brand leaves that to the desk",
  "action_not_allowed:rto": "Wants a return, the brand leaves that to the desk",
  already_prepaid: "Already prepaid", wrote_after_close: "Wrote again after the case was closed",
};
const EVENT = {
  NDR_INGESTED: (d) => ["NDR received", d.source && `via ${d.source}`],
  CONVERSATION_STARTED: (d) => ["Conversation started", LANGUAGE[d.lang] || d.lang],
  MSG_OUT: (d) => ["Bot wrote", clip(d.preview)],
  MSG_IN: (d) => ["Customer wrote", clip(d.preview)],
  INTENT: (d) => ["Understood as", words(d.intent)],
  LLM_FALLBACK: (d) => ["Asked the language model", d.intent && `${words(d.intent)} (${d.confidence})`],
  PROPOSED: (d) => ["Proposed", draftText(d.draft)],
  CONFIRMED: (d) => ["Customer confirmed", list(d.actions)],
  PINCODE_CHECKED: (d) => ["Pincode checked", d.valid === false ? "not valid" : d.serviceable ? "serviceable" : "not serviceable"],
  TMS_WRITE_ATTEMPT: (d) => [`TMS write, try ${d.n}`, `${d.path}: ${d.http ? `HTTP ${d.http}` : "no answer"} in ${d.ms} ms`],
  TMS_WRITE_OK: (d) => ["TMS write done", words(d.action) + (d.replay ? ", already on record" : "")],
  TMS_WRITE_VERIFIED: (d) => ["TMS write verified", `${words(d.action)}, seen on the shipment`],
  TMS_WRITE_UNKNOWN: (d) => ["TMS write not confirmed", `${words(d.action)}, will retry with the same key`],
  TMS_WRITE_REJECTED: (d) => ["TMS rejected the write", [words(d.action), d.error].filter(Boolean).join(": ")],
  WRITE_REJECTED: (d) => ["Write rejected", [words(d.action), d.code].filter(Boolean).join(": ")],
  REMINDER_SENT: () => ["Reminder sent"],
  CALL_RINGING: () => ["Calling the customer", "no reply to the reminder"],
  CALL_ANSWERED: () => ["Customer picked up"],
  CALL_MISSED: () => ["Call not answered"],
  HANDOFF: (d) => ["Handed to the desk", attentionText(d.reason)],
  OPTED_OUT: () => ["Customer opted out"],
  CLOSED: (d) => ["Closed", words(d.reason)],
  TAKEOVER: () => ["Desk took over", "the bot is silent"],
  RELEASE: () => ["Given back to the bot"],
  CASE_CLOSED: () => ["Case closed", "by the desk"],
  HUMAN_MSG: (d) => ["Desk wrote", clip(d.preview)],
  BOT_REPLY_HELD: (d) => ["Bot reply held back", `the desk had taken over: ${clip(d.preview)}`],
  DESK_ACTION: (d) => ["Desk request", [OUTCOME_ASK[d.action] || words(d.action), slotText(d), d.reason && `reason: ${d.reason}`].filter(Boolean).join(", ")],
  SUPPRESSED: () => ["Not messaged", "already settled or opted out"],
  // the TMS's own entries
  DELIVERY_FAILED: (d) => ["Delivery failed", REASON[d.text] || d.text],
  REATTEMPT_SCHEDULED: (d) => ["New attempt scheduled", d.text],
  ADDRESS_UPDATED: (d) => ["Address updated", d.text],
  PAYMENT_LINK_SENT: (d) => ["Payment link sent", d.text],
  RTO_CONFIRMED: (d) => ["Return confirmed", d.text],
  CUSTOMER_OPTED_OUT: (d) => ["Customer opted out", d.text],
};
const BAD_EVENTS = new Set(["TMS_WRITE_UNKNOWN", "TMS_WRITE_REJECTED", "WRITE_REJECTED", "HANDOFF", "DELIVERY_FAILED"]);

const $ = (id) => document.getElementById(id);
const FILTER_IDS = ["reason", "brand", "language", "outcome"];
const params = new URLSearchParams(location.search);
const view = {
  tenant: params.get("tenant") || "", state: params.get("state") || "", q: params.get("q") || "",
  page: Math.max(1, parseInt(params.get("page"), 10) || 1), id: params.get("id") || "",
};
for (const id of FILTER_IDS) view[id] = params.get(id) || "";

// ---------------------------------------------------------------- helpers

const clip = (preview) => (preview && preview.length >= 80 ? `${preview}…` : preview); // stored as 80 characters
const list = (items) => (items || []).map(words).join(", ");
const attentionText = (code) => (code ? ATTENTION[code] || sentence(code) : "");

const IST = { timeZone: "Asia/Kolkata" };
const fmtTime = new Intl.DateTimeFormat("en-IN", { ...IST, hour: "numeric", minute: "2-digit" });
const fmtDay = new Intl.DateTimeFormat("en-IN", { ...IST, weekday: "short", day: "numeric", month: "short" });
const fmtFull = new Intl.DateTimeFormat("en-IN", { ...IST, dateStyle: "medium", timeStyle: "medium" });
const day = (iso) => fmtDay.format(new Date(iso));
const time = (iso) => fmtTime.format(new Date(iso));
const stamp = (iso) => (day(iso) === fmtDay.format(new Date()) ? time(iso) : day(iso));
const timeTag = (iso, text) => h("time", { datetime: iso, title: `${fmtFull.format(new Date(iso))} IST` }, text);

function slotText(slot) {
  if (!slot || !slot.date) return "";
  const date = new Date(`${slot.date}T12:00:00+05:30`);
  return `${isNaN(date) ? slot.date : fmtDay.format(date)}, ${slot.slot || ""}`;
}

function draftText(draft) {
  if (!draft) return "";
  return [draft.reattempt && slotText(draft.reattempt), draft.address && "new address",
    draft.prepaid && "pay online", draft.rto && "return the order"].filter(Boolean).join(" + ");
}

function badge(row) {
  const kind = row.attention ? "alert" : { RESOLVED: "good", AWAIT_INFO: "open", AWAIT_CONFIRM: "open" }[row.state] || "calm";
  return h("span", { class: `badge ${kind}` }, STATE_LABEL[row.state] || sentence(row.state));
}

/** Redraw only when the data changed, so scrolling and text selection survive the polling. */
const drawn = new Map();
function changed(name, data) {
  const text = JSON.stringify(data);
  if (drawn.get(name) === text) return false;
  drawn.set(name, text);
  return true;
}

// ---------------------------------------------------------------- server

async function call(path, options) {
  const res = await fetch(`/api/ops/${path}`, { cache: "no-store", ...options });
  if (res.status === 401) {
    location.replace("/console/login");
    throw new Error("logged out");
  }
  return res;
}

async function get(path, query = {}) {
  const res = await call(`${path}?${new URLSearchParams(Object.entries(query).filter(([, v]) => v))}`);
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

/** A change. Throws an Error whose message can be shown; ``needsReason``: allowed, if the desk says why. */
async function post(path, body) {
  const res = await call(path, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  }).catch(() => { throw new Error("The server did not answer. Check the timeline before you try again."); });
  const answer = await res.json().catch(() => ({}));
  if (res.ok) return answer;
  const detail = answer.detail || {};
  const error = new Error(detail.message || "That did not work. Try again.");
  error.needsReason = Boolean(detail.needs_reason);
  throw error;
}

let timer = 0;
let polls = 0;
let run = 0; // a newer refresh makes the answers of older ones irrelevant

async function refresh() {
  clearTimeout(timer);
  const mine = ++run;
  if (document.hidden) return setLive("paused"); // the database can only sleep if nobody asks
  try {
    if (polls++ % FILTERS_EVERY === 0) {
      const options = await get("filters", { tenant: view.tenant });
      if (mine !== run) return;
      if (!view.tenant) view.tenant = options.tenant || "";
      drawFilters(options);
      linkMetrics();
    }
    const { id, ...query } = view;
    const [rows, detail] = await Promise.all([
      get("conversations", query), id ? get(`conversations/${encodeURIComponent(id)}`) : null,
    ]);
    if (mine !== run) return;
    if (detail && detail.id !== id) { // the bot has written to this customer since: follow the conversation
      view.id = detail.id;
      saveUrl();
    }
    drawStates(rows);
    drawList(rows);
    if (mine !== run) return; // the list was past its last page and asked again
    drawDetail(detail);
    setLive("live");
  } catch {
    if (mine !== run) return;
    setLive("offline");
  }
  timer = setTimeout(refresh, POLL_MS);
}

function setLive(state) {
  const el = $("live");
  el.className = `live ${state}`;
  const text = { live: "Live", paused: "Paused", offline: "No connection, retrying" }[state];
  if (el.textContent !== text) el.textContent = text;
}

function saveUrl() {
  const query = new URLSearchParams(Object.entries(view).filter(([k, v]) => v && !(k === "page" && v === 1)));
  history.replaceState(null, "", `/console?${query}`);
  linkMetrics();
}

/** The metrics open for the account that is on screen. */
function linkMetrics() {
  $("to-metrics").href = `/console/metrics?${new URLSearchParams({ tenant: view.tenant })}`;
}

function go(change) {
  Object.assign(view, change);
  if (!("page" in change) && !("id" in change)) view.page = 1;
  saveUrl();
  refresh();
}

// ---------------------------------------------------------------- list

function drawFilters(options) {
  if (!changed("filters", [options, view.tenant])) return;
  const fill = (id, entries, value) => {
    // Keep a value from the URL visible even if this account has no such row.
    if (value && !entries.some(([v]) => v === value)) entries.push([value, value]);
    $(id).replaceChildren(...entries.map(([v, label]) => h("option", { value: v }, label)));
    $(id).value = value;
  };
  fill("tenant", options.tenants.map((t) => [t.id, t.label]), view.tenant);
  fill("reason", [["", "Any reason"], ...options.reason.map((r) => [r, REASON[r] || sentence(r)])], view.reason);
  fill("brand", [["", "Any brand"], ...options.brand.map((b) => [b, b])], view.brand);
  fill("language", [["", "Any language"], ...options.language.map((l) => [l, LANGUAGE[l] || l])], view.language);
  fill("outcome", [["", "Any outcome"], ...options.outcome.map((o) => [o, OUTCOME[o] || sentence(o)])], view.outcome);
}

function drawStates(data) {
  if (!changed("states", [data.counts, data.all, view.state])) return;
  const focused = document.activeElement && document.activeElement.dataset.state;
  $("states").replaceChildren(...STATES.map((entry) => {
    if (!entry) return h("li", { class: "gap", role: "separator" });
    const [state, label] = entry;
    const n = state ? data.counts[state] || 0 : data.all;
    return h("li", {}, h("button", {
      type: "button", "data-state": state || "all", "aria-pressed": String(view.state === state),
      class: [n ? "" : "none", state === "attention" && n ? "alert" : ""].join(" ").trim() || null,
      onclick: () => go({ state }),
    }, h("span", {}, label), h("b", {}, n.toLocaleString("en-IN"))));
  }));
  if (focused) $("states").querySelector(`[data-state="${CSS.escape(focused)}"]`)?.focus();
}

function drawList(data) {
  const from = (data.page - 1) * data.per_page;
  if (!data.rows.length && data.page > 1 && data.total) return go({ page: Math.ceil(data.total / data.per_page) });
  $("range").textContent = data.rows.length
    ? `${from + 1}–${from + data.rows.length} of ${data.total.toLocaleString("en-IN")}` : "";
  $("prev").disabled = data.page <= 1;
  $("next").disabled = from + data.rows.length >= data.total;
  if (!changed("list", [data.rows, view.id, new Date().toDateString()])) return;

  const box = $("list");
  if (!data.rows.length) {
    const filtered = view.state || view.q || FILTER_IDS.some((id) => view[id]);
    box.replaceChildren(h("div", { class: "empty" },
      h("p", {}, filtered ? "No shipment matches these filters." : "No failed deliveries yet. New ones appear here by themselves."),
      filtered && h("button", { type: "button", onclick: clearFilters }, "Clear filters")));
    return;
  }
  const focused = document.activeElement && document.activeElement.dataset.row;
  box.replaceChildren(...data.rows.map((row) => h("button", {
    type: "button", class: `row${row.attention ? " alert" : ""}`, "data-row": row.id,
    "aria-current": row.id === view.id ? "true" : null, onclick: () => go({ id: row.id }),
  },
  h("span", { class: "line" }, h("strong", {}, row.customer || "Unknown customer"),
    row.changed_at && timeTag(row.changed_at, stamp(row.changed_at))),
  h("span", { class: "line meta" }, h("span", { class: "awb" }, row.awb),
    h("span", {}, [row.brand, row.city].filter(Boolean).join(" · "))),
  h("span", { class: "said" }, row.last_message || REASON[row.reason] || sentence(row.reason)),
  h("span", { class: "line tags" }, badge(row),
    row.attention_reason && row.attention ? h("span", { class: "why" }, attentionText(row.attention_reason))
      : row.outcome && h("span", { class: "why" }, OUTCOME[row.outcome] || sentence(row.outcome)),
    row.mark && h("span", { class: "badge test" }, row.mark)))));
  if (focused) box.querySelector(`[data-row="${CSS.escape(focused)}"]`)?.focus();
}

// ---------------------------------------------------------------- one shipment

let shown = ""; // conversation on screen, to know when to jump to the newest message
let current = null; // the same, as last read from the server

function drawDetail(d) {
  $("panes").classList.toggle("open", Boolean(view.id));
  if (!changed("detail", [view.id, d])) return;
  current = d;
  const box = $("detail");
  if (!d) {
    shown = "";
    box.replaceChildren(h("div", { class: "empty" }, h("p", {}, view.id
      ? "This shipment is not in the console any more." : "Pick a shipment to read the chat and its timeline.")));
    return;
  }
  const same = shown === d.id;
  if (!same) { // the frame stays while the chat is open, so polling never touches what the desk is typing
    shown = d.id;
    drawn.delete("desk");
    box.replaceChildren(h("header", { class: "who" }),
      h("div", { class: "talk" }, h("div", { class: "chat lines-box", tabindex: "0", "aria-label": "Chat" }, h("div", {})), h("div", { class: "reply" })),
      h("div", { class: "side", tabindex: "0", "aria-label": "Shipment and timeline" }));
  }
  const [who, chat, side] = [".who", ".chat", ".side"].map((name) => box.querySelector(name));
  const sideTop = same ? side.scrollTop : 0;

  const s = d.shipment;
  who.replaceChildren(
    h("button", { type: "button", class: "back quiet", onclick: () => go({ id: "" }) }, "Back"),
    h("div", {}, h("h2", {}, s.customer || "Unknown customer"),
      h("p", {}, h("span", { class: "awb" }, s.awb), ` · ${[s.brand, REASON[s.reason] || sentence(s.reason)].filter(Boolean).join(" · ")}`)),
    h("div", { class: "now" }, badge(d), d.attention && d.attention_reason && h("span", { class: "why" }, attentionText(d.attention_reason))));
  drawLines(chat, chatNodes(d), !same);
  side.replaceChildren(card(d), timeline(d));
  drawReply(d, box.querySelector(".reply"));
  side.scrollTop = sideTop;
}

function chatNodes(d) {
  if (!d.contacted) {
    const why = {
      new: "The first message goes out shortly.",
      backlog: "This delivery failed too long ago for an automatic message, so nobody has written to the customer.",
      failed: "The TMS no longer has this shipment, so nobody has written to the customer.",
    }[d.state] || "Nobody has written to this customer yet.";
    return [h("div", { class: "empty" }, h("p", {}, why))];
  }
  if (!d.messages.length) {
    return [h("div", { class: "empty" }, h("p", {}, d.human ? "Nobody has written to this customer yet. Write the first message below."
      : "No message was sent: the shipment was already settled, or the customer had opted out."))];
  }
  const nodes = [];
  let last = "";
  for (const m of d.messages) {
    if (day(m.at) !== last) nodes.push(h("p", { class: "day" }, last = day(m.at)));
    const who = { customer: d.shipment.customer || "Customer", bot: "Bot", human: "Desk" }[m.from] || sentence(m.from);
    nodes.push(h("div", { class: `msg ${m.from === "customer" ? "in" : "out"} ${m.from === "human" ? "human" : ""}` },
      h("p", { dir: "auto" }, m.text), h("span", { class: "by" }, `${who}, `, timeTag(m.at, time(m.at)))));
  }
  return nodes;
}

function card(d) {
  const s = d.shipment;
  const a = s.address || {};
  const rows = [
    ["Status", s.status ? sentence(s.status).replace(/\b(ndr|rto)\b/gi, (w) => w.toUpperCase())
      : { loading: "Asking the TMS…", unavailable: "The TMS did not answer" }[d.tms.state] || "Unknown"],
    ["Next attempt", slotText(s.next_attempt)],
    ["Outcome", d.outcome && (OUTCOME[d.outcome] || sentence(d.outcome))],
    ["To collect", s.cod_amount !== null && [`₹${Number(s.cod_amount).toLocaleString("en-IN")}`, s.payment_mode && sentence(s.payment_mode).replace(/\bcod\b/i, "COD")].filter(Boolean).join(", ")],
    ["Payment link", s.payment_link],
    ["Phone", s.phone],
    ["Address", [a.line1, a.landmark && `near ${a.landmark}`, [a.city, a.pincode].filter(Boolean).join(" ")].filter(Boolean).join(", ")],
    ["Item", s.items.map((i) => (i.qty > 1 ? `${i.qty} × ${i.name}` : i.name)).filter(Boolean).join(", ")],
    ["Courier note", s.courier_remark],
    ["Brand", [s.brand, s.brand_rules].filter(Boolean).join(": ")],
    ["Failed attempt", s.attempted_at && `No. ${s.attempt_no ?? "?"}, ${day(s.attempted_at)} ${time(s.attempted_at)}`],
    ["Language", LANGUAGE[d.language] || d.language],
    ["Customer's page", d.chat_url && h("a", { href: d.chat_url, target: "_blank", rel: "noopener" }, "Open the chat link")],
  ];
  return h("section", { class: "card" }, h("h3", {}, "Shipment"),
    h("dl", {}, rows.filter(([, v]) => v).flatMap(([k, v]) => [h("dt", {}, k), h("dd", { dir: "auto" }, v)])),
    s.status && d.tms.state === "unavailable" && h("p", { class: "note" }, `The TMS is not answering. Last read ${time(d.tms.at)}.`));
}

function timeline(d) {
  let last = "";
  const items = [];
  for (const e of d.timeline) {
    if (day(e.at) !== last) items.push(h("li", { class: "day" }, last = day(e.at)));
    const [title, detail] = (EVENT[e.type] || ((x) => [sentence(e.type), Object.keys(x).length ? JSON.stringify(x) : ""]))(e.detail);
    items.push(h("li", { class: `${e.source} ${BAD_EVENTS.has(e.type) ? "bad" : ""}` },
      timeTag(e.at, time(e.at)),
      h("div", {}, h("strong", {}, title), e.source === "tms" && h("span", { class: "badge tms" }, "TMS"),
        detail && h("p", { dir: "auto" }, detail))));
  }
  const missing = !d.shipment.status && h("p", { class: "note" }, d.tms.state === "unavailable"
    ? "The TMS did not answer, so its own entries are missing. Trying again." : "Loading the TMS entries…");
  return h("section", { class: "timeline" }, h("h3", {}, "Timeline"), missing, h("ol", {}, ...items));
}

// ---------------------------------------------------------------- what the desk can do

const drafts = new Map(); // unsent text per chat, kept while the desk looks at another one
const ACTIONS = {
  reattempt: { label: "Reschedule", submit: "Book it" },
  address_update: { label: "Fix address", submit: "Update address" },
  prepaid: { label: "Send payment link", submit: "Send link" },
  rto: { label: "Return order", submit: "Confirm return" },
};
const RESULT = {
  done: "Done. The customer has been told in the chat.",
  already: "The TMS already shows this, so nothing was changed or sent.",
  pending: "The TMS did not confirm. We keep trying by ourselves. The customer has not been told yet.",
};

/** The bar under the chat. Rebuilt only when what the desk may do changes. */
function drawReply(d, box) {
  const mode = d.opted_out ? "out" : d.human ? "human" : d.contacted ? "bot" : d.state;
  const note = {
    out: "This customer opted out. Nobody can message them any more.",
    failed: "", new: "", backlog: "", human: "",
    bot: { HANDOFF: "The bot is silent and waits for a person.", CLOSED: "This chat is closed. The bot is silent.",
      SUPPRESSED: "" }[d.state] ?? "The bot is answering this chat.",
  }[mode];
  const closable = d.attention;
  if (!changed("desk", [mode, note, closable])) return;

  const say = h("p", { class: "say", role: "status" });
  const path = `conversations/${encodeURIComponent(d.id)}`;
  /** Runs one change with everything in the bar locked, so a second click cannot start another. */
  const run = async (work) => {
    if (box.dataset.busy) return;
    box.dataset.busy = "1";
    const controls = [...box.querySelectorAll("button, input, select")].filter((el) => !el.disabled);
    controls.forEach((el) => { el.disabled = true; });
    say.className = "say";
    say.textContent = "Working…";
    try {
      say.textContent = (await work()) || "";
    } catch (error) {
      say.className = "say bad";
      say.textContent = error.message;
    }
    delete box.dataset.busy;
    controls.forEach((el) => { el.disabled = false; });
    refresh();
  };
  const caseButton = (what, label, cls) => h("button", { type: "button", class: cls, onclick: () => run(async () => {
    const { id } = await post(`${path}/case`, { do: what });
    if (view.id === d.id && id !== d.id) { view.id = id; saveUrl(); }
  }) }, label);
  const close = closable && caseButton("close", "Close case");

  if (mode !== "human") {
    const canTake = mode !== "out" && mode !== "failed";
    box.replaceChildren(h("div", { class: "bar" }, note && h("p", {}, note), h("span", { class: "fill" }), close,
      canTake && caseButton("take_over", d.contacted ? "Take over" : "Write to this customer", "primary")), say);
    return;
  }

  const form = h("div", {});
  const text = h("textarea", {
    rows: "2", maxlength: "1000", placeholder: "Write to the customer", "aria-label": "Message to the customer",
    onkeydown: sendOnEnter, oninput: (e) => drafts.set(d.id, e.target.value),
  });
  text.value = drafts.get(d.id) || "";
  box.replaceChildren(
    h("div", { class: "bar" },
      ...Object.entries(ACTIONS).map(([kind, a]) => h("button", { type: "button", onclick: () => run(async () => {
        form.replaceChildren(await actionForm(kind, path, run, () => form.replaceChildren()));
        form.querySelector("select, input, button").focus();
      }) }, a.label)),
      h("span", { class: "fill" }), caseButton("release", "Give back to bot"), close),
    form,
    h("form", { class: "write", onsubmit: (e) => {
      e.preventDefault();
      const words = text.value.trim();
      if (words) run(async () => {
        await post(`${path}/messages`, { text: words });
        if (text.value.trim() === words) text.value = ""; // unless they typed on
        drafts.set(d.id, text.value);
      });
    } }, text, h("button", { type: "submit", class: "primary" }, "Send")),
    say);
  text.focus();
}

async function actionForm(kind, path, run, done) {
  const a = (current && current.shipment.address) || {};
  const field = (name, label, props) => h("label", {}, label, h("input", { name, required: true, autocomplete: "off", ...props }));
  const fields = {
    reattempt: async () => [h("label", {}, "New slot", h("select", { name: "when", required: true },
      ...(await get("slots")).map((x) => h("option", { value: `${x.date} ${x.slot}` }, slotText(x)))))],
    address_update: () => [
      field("line1", "House and street", { value: a.line1, maxlength: "200" }),
      field("landmark", "Landmark", { value: a.landmark, maxlength: "120" }),
      field("pincode", "Pincode", { value: a.pincode, pattern: "[1-9][0-9]{5}", inputmode: "numeric", title: "6 digits" })],
    prepaid: () => [h("p", {}, "The customer gets a link to pay online, so no cash is needed at the door.")],
    rto: () => [h("p", {}, "The parcel goes back to the seller. Only do this if the customer does not want it.")],
  }[kind];
  const why = h("div", { class: "why-box" });
  const submit = h("button", { type: "submit", class: "primary" }, ACTIONS[kind].submit);
  return h("form", { class: "act", onsubmit: (e) => {
    e.preventDefault();
    const { when, ...data } = Object.fromEntries(new FormData(e.target)); // read before run() disables the fields
    if (when) [data.day, data.slot] = when.split(" ");
    run(async () => {
      try {
        const { result } = await post(`${path}/actions`, { action: kind, ...data });
        done();
        return RESULT[result];
      } catch (error) {
        if (!error.needsReason) throw error;
        if (!why.firstChild) {
          why.append(h("p", {}), h("label", {}, "Reason (kept in the timeline)",
            h("input", { name: "reason", required: true, maxlength: "300", autocomplete: "off" })));
          submit.textContent = "Do it anyway";
        }
        why.firstChild.textContent = error.message;
        return "";
      }
    });
  } }, h("strong", {}, ACTIONS[kind].label), ...(await fields()), why,
  h("div", { class: "bar" }, submit, h("button", { type: "button", class: "quiet", onclick: done }, "Cancel")));
}

// ---------------------------------------------------------------- controls

function clearFilters() {
  for (const id of FILTER_IDS) $(id).value = "";
  $("q").value = "";
  go({ state: "", q: "", ...Object.fromEntries(FILTER_IDS.map((id) => [id, ""])) });
}

for (const id of FILTER_IDS) $(id).addEventListener("change", (e) => go({ [id]: e.target.value }));
$("tenant").addEventListener("change", (e) => {
  polls = 0; // the filter options belong to the account
  view.id = "";
  for (const id of FILTER_IDS) view[id] = "";
  go({ tenant: e.target.value, state: "" });
});
$("q").value = view.q;
let typing = 0;
$("q").addEventListener("input", (e) => {
  clearTimeout(typing);
  typing = setTimeout(() => go({ q: e.target.value.trim() }), 250);
});
$("filters").addEventListener("submit", (e) => e.preventDefault());
$("prev").addEventListener("click", () => { $("list").scrollTop = 0; go({ page: view.page - 1 }); });
$("next").addEventListener("click", () => { $("list").scrollTop = 0; go({ page: view.page + 1 }); });
$("logout").addEventListener("click", async () => {
  await fetch("/console/logout", { method: "POST" }).catch(() => {});
  location.replace("/console/login");
});
document.addEventListener("visibilitychange", refresh);
if (window.top !== window) document.body.classList.add("framed"); // on the demo page
refresh();
