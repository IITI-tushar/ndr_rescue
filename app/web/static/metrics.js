"use strict";
/* The metrics page. Built with h() like the console: never use innerHTML. */

const POLL_MS = 15000;
const FILTERS = ["tenant", "since", "until", "reason", "brand", "language"];
const ENDING = {
  rescued: "Rescued", returned: "Return confirmed", opted_out: "Opted out", closed: "Closed, no change",
  with_desk: "With the desk", open: "Still talking to the bot",
};
const FIX = { reattempt: "New slot booked", address: "Address corrected", prepaid: "Payment link sent" };

const $ = (id) => document.getElementById(id);
const view = Object.fromEntries(FILTERS.map((id) => [id, new URLSearchParams(location.search).get(id) || ""]));
let timer = 0;
let run = 0; // a newer refresh makes the answers of older ones irrelevant
let drawn = "";
let accounts = [];
let breakdown = "reason";

const count = (n) => n.toLocaleString("en-IN");
const share = (n, of) => (of ? `${Math.round((100 * n) / of)}%` : "–");
const plural = (n, one, many = `${one}s`) => `${count(n)} ${n === 1 ? one : many}`;
const rupees = (n) => `₹${n.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

function duration(minutes) {
  if (minutes === null) return "–";
  if (minutes < 1) return "under 1 min";
  if (minutes < 60) return `${Math.round(minutes)} min`;
  const total = Math.round(minutes);
  return total < 48 * 60 ? `${Math.floor(total / 60)} h ${total % 60} min` : `${Math.round(total / 1440)} days`;
}

async function get(path, query) {
  const res = await fetch(`/api/ops/${path}?${new URLSearchParams(Object.entries(query).filter(([, v]) => v))}`, { cache: "no-store" });
  if (res.status === 401) location.replace("/console/login?next=/console/metrics");
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

function setLive(state) {
  $("live").className = `live ${state}`;
  $("live").textContent = { live: "Live", paused: "Paused", offline: "No connection, retrying" }[state];
}

async function refresh({ options = false } = {}) {
  clearTimeout(timer);
  const mine = ++run;
  if (document.hidden) return setLive("paused"); // the database can only sleep if nobody asks
  try {
    if (options || !accounts.length) {
      const boxes = await get("filters", { tenant: view.tenant });
      if (mine !== run) return;
      view.tenant = boxes.tenant || "";
      drawFilters(boxes);
    }
    const data = await get("metrics", view);
    if (mine !== run) return;
    draw(data);
    setLive("live");
  } catch {
    if (mine !== run) return;
    setLive("offline");
  }
  timer = setTimeout(refresh, POLL_MS);
}

function drawFilters(boxes) {
  accounts = boxes.tenants;
  const fill = (id, entries) => {
    if (view[id] && !entries.some(([value]) => value === view[id])) entries.push([view[id], view[id]]);
    $(id).replaceChildren(...entries.map(([value, label]) => h("option", { value }, label)));
    $(id).value = view[id];
  };
  fill("tenant", accounts.map((t) => [t.id, t.label]));
  fill("reason", [["", "Any"], ...boxes.reason.map((r) => [r, REASON[r] || sentence(r)])]);
  fill("brand", [["", "Any"], ...boxes.brand.map((b) => [b, b])]);
  fill("language", [["", "Any"], ...boxes.language.map((l) => [l, LANGUAGE[l] || l])]);
  $("since").value = view.since;
  $("until").value = view.until;
}

// ---------------------------------------------------------------- drawing

/** One row of a bar list. The width is set through the DOM: the page's policy forbids style attributes. */
function bar(label, n, of, title) {
  const fill = h("span", {});
  fill.style.width = `${of ? (100 * n) / of : 0}%`;
  return h("li", { title }, h("span", { class: "name" }, label), h("span", { class: "track", "aria-hidden": "true" }, fill),
    h("b", {}, count(n)), h("span", { class: "of" }, share(n, of)));
}

const tile = (label, value, note) => h("div", { class: "tile" }, h("h3", {}, label), h("p", { class: "value" }, value), h("p", { class: "note" }, note));

function draw(d) {
  const text = JSON.stringify([d, breakdown]);
  if (text === drawn) return;
  drawn = text;
  const account = (accounts.find((t) => t.id === d.tenant) || {}).label;
  if (!d.contacted) {
    $("numbers").replaceChildren(h("div", { class: "empty" }, h("p", {}, d.failed
      ? `${plural(d.failed, "delivery", "deliveries")} failed, and nobody has been contacted yet.`
      : "No failed delivery matches these filters.")));
    return;
  }
  const { cost, llm, writes, minutes_to_resolve: t } = d;
  const fixes = Object.entries(d.fixes).filter(([, n]) => n).map(([k, n]) => `${FIX[k].toLowerCase()} ${count(n)}`).join(", ");

  $("numbers").replaceChildren(
    account === "Simulated customers" && h("p", { class: "banner" },
      "Simulated: sample customers who answer at once. Use this to try the page. The times are not realistic."),
    h("section", { class: "lead" },
      h("div", { class: "hero" }, h("h2", {}, "Rescued"), h("p", { class: "value" }, share(d.rescued, d.contacted)),
        h("p", {}, `${count(d.rescued)} of ${plural(d.contacted, "contacted customer")}`),
        fixes && h("p", { class: "note" }, sentence(fixes))),
      h("div", {}, h("h2", {}, "How far they got"),
        h("ul", { class: "bars" },
          bar("Contacted", d.contacted, d.contacted, "A first message went out"),
          bar("Replied", d.replied, d.contacted, "The customer wrote back"),
          bar("Resolved", d.resolved, d.contacted, "Rescued, returned, opted out or closed"),
          bar("Rescued", d.rescued, d.contacted, "A new slot, a new address or a payment link is confirmed in the TMS")),
        h("p", { class: "note" }, `${plural(d.failed, "delivery", "deliveries")} failed in this period. Old ones are not messaged by the bot.`)),
      h("div", {}, h("h2", {}, "Where they stand now"),
        h("ul", { class: "bars" }, Object.entries(ENDING).map(([key, label]) => bar(label, d.endings[key], d.contacted))))),
    h("section", { class: "tiles" },
      tile("Time to resolve, median", duration(t.median), t.count ? `9 in 10 within ${duration(Math.max(1, t.p90))}, from the failed attempt` : "Nothing resolved yet"),
      tile("Contacted within 30 min", share(d.contacted_in_time, d.contacted), `${count(d.contacted_in_time)} of ${count(d.contacted)}, from the failed attempt`),
      tile("Handed to the desk", share(d.handed_over, d.contacted), `${plural(d.handed_over, "case")}, ${plural(d.reminded, "reminder")} sent`),
      tile("Opted out", share(d.opted_out, d.contacted), plural(d.opted_out, "customer")),
      tile("Cost per rescue", cost.per_rescue === null ? "–" : rupees(cost.per_rescue),
        `${plural(cost.messages, "message")} at ₹${cost.inr_per_message}, plus ${rupees(llm.inr)} for the language model. Hosting is not included.`),
      tile("Language model", plural(llm.calls, "call"), `for ${plural(llm.customer_messages, "customer message")}. The rules read the rest.`),
      tile("TMS writes", `${count(writes.confirmed)} of ${count(writes.total)} confirmed`,
        [plural(writes.retries, "retry", "retries"), writes.verified && `${count(writes.verified)} found on the shipment after a lost answer`,
          writes.unconfirmed && `${count(writes.unconfirmed)} not confirmed yet`, writes.rejected && `${count(writes.rejected)} rejected`].filter(Boolean).join(", "))),
    table(d));
}

function table(d) {
  const names = { reason: "Reason", language: "Language", brand: "Brand" };
  const label = { reason: (k) => REASON[k] || sentence(k), language: (k) => LANGUAGE[k] || k, brand: (k) => k }[breakdown];
  return h("section", { class: "split" },
    h("div", { class: "bar", role: "group", "aria-label": "Break down by" }, h("h2", {}, "Break down by"),
      Object.entries(names).map(([key, name]) => h("button", { type: "button", "aria-pressed": String(key === breakdown), onclick: () => {
        breakdown = key;
        draw(d);
        document.querySelector('.split [aria-pressed="true"]').focus();
      } }, name))),
    h("div", { class: "scroll", tabindex: "0", role: "region", "aria-label": "Breakdown" }, h("table", {},
      h("thead", {}, h("tr", {}, [names[breakdown], "Contacted", "Replied", "Resolved", "Rescued", "Rescued %"].map((c) => h("th", { scope: "col" }, c)))),
      h("tbody", {}, d.by[breakdown].filter((r) => r.contacted).map((r) => h("tr", {}, h("th", { scope: "row" }, label(r.key) || "Unknown"),
        [r.contacted, r.replied, r.resolved, r.rescued].map((n) => h("td", {}, count(n))), h("td", {}, share(r.rescued, r.contacted))))))));
}

// ---------------------------------------------------------------- controls

for (const id of FILTERS) {
  $(id).addEventListener("change", (e) => {
    view[id] = e.target.value;
    if (id === "tenant") view.reason = view.brand = view.language = ""; // the options belong to the account
    history.replaceState(null, "", `/console/metrics?${new URLSearchParams(Object.entries(view).filter(([, v]) => v))}`);
    refresh({ options: id === "tenant" });
  });
}
$("filters").addEventListener("submit", (e) => e.preventDefault());
document.addEventListener("visibilitychange", () => refresh());
refresh();
