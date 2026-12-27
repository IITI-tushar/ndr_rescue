"use strict";
/* The demo: a fresh delivery in the TMS sandbox, the customer's chat and the desk side by side. */

const $ = (id) => document.getElementById(id);
const say = (text, bad) => { $("say").textContent = text; $("say").className = bad ? "say bad" : "say"; };
const SIMULATED = 20;
let chat = null; // the demo chat on screen: {id, tenant, chat_url}
let timer = 0;

async function call(path, body, area = "/api/ops/demo") {
  const res = await fetch(`${area}${path}`, body === undefined ? { cache: "no-store" } : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  }).catch(() => { throw new Error("The server did not answer. Try again."); });
  if (res.status === 401) {
    location.replace("/console/login?next=/demo");
    throw new Error("Logged out");
  }
  const answer = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error((answer.detail && answer.detail.message) || "That did not work. Try again.");
  return answer;
}

/** Runs one request with its button locked, so a double click does not send two. */
async function run(button, working, work) {
  button.disabled = true;
  say(working);
  try {
    say(await work());
  } catch (error) {
    say(error.message, true);
  }
  button.disabled = false;
}

$("reason").append(...Object.entries(REASON).map(([value, label]) => h("option", { value }, label)));
$("language").append(...Object.entries(LANGUAGE).map(([value, label]) => h("option", { value }, label)));
call("/brands", undefined, "/api/ops").then((brands) => $("brand").append(...Object.entries(brands).map(
  ([name, rules]) => h("option", { value: name }, `${name} (${rules.charAt(0).toLowerCase()}${rules.slice(1)})`))), () => {});

$("start").addEventListener("submit", (event) => {
  event.preventDefault();
  run($("start").querySelector(".primary"), "Creating a delivery in the TMS…", async () => {
    chat = await call("/chats", { reason: $("reason").value, language: $("language").value, brand: $("brand").value || null });
    $("stage").replaceChildren(
      h("iframe", { src: chat.chat_url, title: "The customer's chat" }),
      h("iframe", { src: `/console?${new URLSearchParams({ tenant: chat.tenant, id: chat.id })}`, title: "The desk" }));
    $("silence").hidden = false;
    return "Answer as the customer on the left.";
  });
});

$("silence").addEventListener("click", () => run($("silence"), "Skipping the wait…", async () => ({
  reminder: "The one reminder went out. Click again for the call.",
  call: "The bot is calling: answer on the left, with sound on. Nobody picks up for a minute, or one more click, and the case goes to the desk.",
  handoff: "No answer, so the case is with the desk now.",
  nothing: "The bot is not waiting for this customer, so there is nothing to skip.",
}[(await call(`/chats/${chat.id}/silence`, {})).result])));

// ---------------------------------------------------------------- simulated customers

let seen = false; // a simulation ran while this page was open

function drawSimulation(s) {
  $("simulate").disabled = s.running;
  $("simulate").textContent = s.running ? `Simulating, ${s.done + s.failed} of ${s.total}` : `Simulate ${SIMULATED} customers`;
  clearTimeout(timer);
  if (s.running) {
    seen = true;
    timer = setTimeout(watch, 3000);
  } else if (seen) {
    seen = false;
    say(`${s.done} simulated customers are done${s.failed ? `, ${s.failed} failed` : ""}. See Metrics, account "Simulated customers".`, !s.done);
  }
}

const watch = () => call("").then(drawSimulation, () => { timer = setTimeout(watch, 10000); });

$("simulate").addEventListener("click", async () => {
  $("simulate").disabled = true;
  try {
    drawSimulation(await call("/simulation", { customers: SIMULATED }));
    say("They have an account of their own, so the live numbers do not change. This takes a few minutes.");
  } catch (error) {
    say(error.message, true);
    watch();
  }
});
watch();
