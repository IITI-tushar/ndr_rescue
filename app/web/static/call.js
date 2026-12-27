"use strict";
/* The call to a customer who did not answer the reminder. The browser speaks what the server sends, and shows it too:
   not every computer has a Hindi or Tamil voice. Used by chat.js, and uses its url, words() and poll(). */

let line = "idle"; // idle | ringing | open | over
let step = null; // the question on the line

function drawCall(ringing) {
  if (ringing && line === "idle") {
    line = "ringing";
    showCall([words().ringing], [
      h("button", { type: "button", class: "primary", onclick: () => press("answer") }, words().answer),
      h("button", { type: "button", onclick: () => press("decline") }, words().decline)]);
  } else if (!ringing && line === "ringing") {
    endCall(); // missed, or they wrote instead
  }
}

function showCall(lines, buttons) {
  $("call").hidden = false;
  $("call").replaceChildren(...lines.map((text) => h("p", { dir: "auto" }, text)), h("div", { class: "keys" }, buttons));
}

function endCall() {
  line = "over"; // there is only one call per chat
  if (window.speechSynthesis) speechSynthesis.cancel();
  $("call").hidden = true;
}

function speak(lines, voice) {
  if (!window.speechSynthesis) return;
  speechSynthesis.cancel();
  for (const text of lines) {
    const part = new SpeechSynthesisUtterance(text);
    part.lang = voice;
    speechSynthesis.speak(part);
  }
}

async function press(key) {
  line = "open";
  for (const button of $("call").querySelectorAll("button")) button.disabled = true; // one key at a time
  if (key === "decline") endCall();
  try {
    const res = await fetch(`${url}/call`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ press: key, step }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const said = await res.json();
    if (line !== "open") return; // hung up meanwhile
    step = said.step;
    const over = step === "over";
    showCall(said.say, [
      ...said.keys.map((k) => h("button", { type: "button", class: "key", onclick: () => press(k) }, k)),
      h("button", { type: "button", onclick: endCall }, over ? words().close : words().hangup)]);
    speak(said.say, said.voice);
  } catch {
    if (line === "open") showCall([words().lost], [h("button", { type: "button", onclick: endCall }, words().close)]);
  }
  poll(); // the chat shows what was chosen
}
