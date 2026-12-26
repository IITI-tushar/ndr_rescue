"use strict";
/* Ops console. Everything on screen is built with h(), which only ever creates text nodes from data, so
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
const REASON = {
  CUSTOMER_NOT_REACHABLE: "Not reachable", ADDRESS_ISSUE: "Address issue", COD_NOT_READY: "Cash not ready",
  CUSTOMER_REFUSED: "Refused", FUTURE_DELIVERY_REQUESTED: "Asked for later",
};
const LANGUAGE = { en: "English", hi: "Hindi", hinglish: "Hinglish", ta: "Tamil" };
const OUTCOME = {
  reattempt: "New attempt booked", address: "Address updated", address_update: "Address updated",
  prepaid: "Payment link sent", rto: "Return confirmed", opt_out: "Opted out",
};
const ATTENTION = {
  no_reply: "No reply after the reminder", abusive: "Abusive message", customer_asked_human: "Asked for a person",
  pincode_failures: "Pincode failed twice", write_unknown: "TMS write not confirmed", write_failed: "TMS write failed",
  rto_after_reattempt: "Wants a return after booking", reattempt_after_rto: "Wants delivery after a return",
  already_prepaid: "Already prepaid",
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
  HANDOFF: (d) => ["Handed to the desk", attentionText(d.reason)],
  OPTED_OUT: () => ["Customer opted out"],
  CLOSED: (d) => ["Closed", words(d.reason)],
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

/** Element builder. Strings become text nodes, never markup. */
function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? "" : value);
  }
  el.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false && c !== ""));
  return el;
}

const words = (code) => (code ? String(code).replace(/[_:]+/g, " ").toLowerCase() : "");
const sentence = (code) => { const w = words(code); return w.charAt(0).toUpperCase() + w.slice(1); };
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

async function get(path, query = {}) {
  const search = new URLSearchParams(Object.entries(query).filter(([, v]) => v));
  const res = await fetch(`/api/ops/${path}?${search}`, { cache: "no-store" });
  if (res.status === 401) {
    location.replace("/console/login");
    throw new Error("logged out");
  }
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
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
    row.test && h("span", { class: "badge test" }, "test")))));
  if (focused) box.querySelector(`[data-row="${CSS.escape(focused)}"]`)?.focus();
}

// ---------------------------------------------------------------- one shipment

let shown = ""; // conversation on screen, to know when to jump to the newest message

function drawDetail(d) {
  $("panes").classList.toggle("open", Boolean(view.id));
  if (!changed("detail", [view.id, d])) return;
  const box = $("detail");
  if (!d) {
    shown = "";
    box.replaceChildren(h("div", { class: "empty" }, h("p", {}, view.id
      ? "This shipment is not in the console any more." : "Pick a shipment to read the chat and its timeline.")));
    return;
  }
  const chat = box.querySelector(".chat");
  const side = box.querySelector(".side");
  const same = shown === d.id;
  const atEnd = !chat || chat.scrollHeight - chat.scrollTop - chat.clientHeight < 60;
  const keep = same ? { chat: chat ? chat.scrollTop : 0, side: side ? side.scrollTop : 0 } : { side: 0 };
  shown = d.id;

  const s = d.shipment;
  box.replaceChildren(
    h("header", { class: "who" },
      h("button", { type: "button", class: "back quiet", onclick: () => go({ id: "" }) }, "Back"),
      h("div", {}, h("h2", {}, s.customer || "Unknown customer"),
        h("p", {}, h("span", { class: "awb" }, s.awb), ` · ${[s.brand, REASON[s.reason] || sentence(s.reason)].filter(Boolean).join(" · ")}`)),
      h("div", { class: "now" }, badge(d), d.attention && d.attention_reason && h("span", { class: "why" }, attentionText(d.attention_reason)))),
    h("div", { class: "chat", tabindex: "0", "aria-label": "Chat" }, ...chatNodes(d)),
    h("div", { class: "side", tabindex: "0", "aria-label": "Shipment and timeline" }, card(d), timeline(d)));

  const newChat = box.querySelector(".chat");
  newChat.scrollTop = same && !atEnd ? keep.chat : newChat.scrollHeight;
  box.querySelector(".side").scrollTop = keep.side;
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
    return [h("div", { class: "empty" }, h("p", {}, "No message was sent: the shipment was already settled, or the customer had opted out."))];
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
    ["Failed attempt", s.attempted_at && `No. ${s.attempt_no ?? "?"}, ${day(s.attempted_at)} ${time(s.attempted_at)}`],
    ["Language", LANGUAGE[d.language] || d.language],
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
refresh();
