"use strict";
/* The customer's chat. Everything is built with h(), so text is always shown as text. Never use innerHTML. */

const POLL_MS = 3000;
const TEXT = {
  en: { write: "Type a message", send: "Send", retry: "Not sent. Try again", typing: "typing…",
    out: "You are unsubscribed. We won't message you again.", bad: "This link does not work.", team: "Dellivery team",
    ringing: "Dellivery is calling", answer: "Answer", decline: "Decline", hangup: "Hang up", close: "Close", lost: "The call was cut off." },
  hinglish: { write: "Message likhiye", send: "Bhejiye", retry: "Nahi gaya. Dobara bhejiye", typing: "likh rahe hain…",
    out: "Aap unsubscribe ho gaye hain. Hum dobara message nahi karenge.", bad: "Yeh link kaam nahi karta.", team: "Dellivery team",
    ringing: "Dellivery ka call aa raha hai", answer: "Uthaiye", decline: "Kaatiye", hangup: "Call kaatiye", close: "Band kijiye", lost: "Call kat gaya." },
  hi: { write: "संदेश लिखिए", send: "भेजिए", retry: "नहीं गया। दोबारा भेजिए", typing: "लिख रहे हैं…",
    out: "आपको सूची से हटा दिया गया है। हम दोबारा संदेश नहीं भेजेंगे।", bad: "यह लिंक काम नहीं करता।", team: "Dellivery टीम",
    ringing: "Dellivery का कॉल आ रहा है", answer: "उठाइए", decline: "काटिए", hangup: "कॉल काटिए", close: "बंद कीजिए", lost: "कॉल कट गया।" },
  ta: { write: "செய்தியை எழுதுங்கள்", send: "அனுப்பு", retry: "அனுப்பப்படவில்லை. மீண்டும் முயற்சிக்கவும்", typing: "எழுதுகிறது…",
    out: "நீங்கள் விலக்கப்பட்டுவிட்டீர்கள். இனி செய்தி அனுப்ப மாட்டோம்.", bad: "இந்த இணைப்பு வேலை செய்யவில்லை.", team: "Dellivery குழு",
    ringing: "Dellivery அழைக்கிறது", answer: "எடுக்கவும்", decline: "நிராகரி", hangup: "அழைப்பை முடி", close: "மூடு", lost: "அழைப்பு துண்டிக்கப்பட்டது." },
};

const $ = (id) => document.getElementById(id);
const url = `/api/chat/${encodeURIComponent(location.pathname.split("/").pop())}`;
const fmtTime = new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", hour: "numeric", minute: "2-digit" });
const fmtDay = new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", weekday: "short", day: "numeric", month: "short" });

let chat = null; // the last answer of the server
let waiting = []; // messages of this customer that the server has not confirmed: {text, failed}
let queue = Promise.resolve(); // one at a time, so they arrive in the order they were written
let timer = 0;
let drawn = "";

const words = () => TEXT[chat && chat.language] || TEXT.en;
const newest = (c) => (c && c.messages.length ? c.messages[c.messages.length - 1].id : 0);

/** A slow poll may answer after a newer send: never go back in time. */
function accept(answer) {
  if (newest(answer) >= newest(chat)) chat = answer;
}

async function poll() {
  clearTimeout(timer);
  if (document.hidden) return;
  try {
    const res = await fetch(url, { cache: "no-store" });
    if (res.status === 404) return broken();
    if (res.ok) {
      accept(await res.json());
      draw();
    }
  } catch { /* offline: the next poll tries again */ }
  timer = setTimeout(poll, POLL_MS);
}

function broken() {
  $("write").hidden = true;
  $("note").hidden = false;
  $("note").textContent = words().bad;
}

function send(item) {
  item.failed = false;
  draw(true);
  queue = queue.then(async () => {
    try {
      const res = await fetch(`${url}/messages`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text: item.text }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      accept(await res.json());
      waiting = waiting.filter((w) => w !== item);
    } catch {
      item.failed = true;
    }
    draw();
  });
}

/** Payment links are clickable. Only in our own messages, and only https. */
function withLinks(text) {
  return text.split(/(https:\/\/[^\s<>"']*[^\s<>"'.,;:!?।)])/).map((part, i) => (i % 2
    ? h("a", { href: part, target: "_blank", rel: "noopener noreferrer" }, part) : part));
}

function draw(toEnd = false) {
  if (!chat) return;
  drawCall(chat.ringing);
  const state = JSON.stringify([chat, waiting]);
  if (state === drawn) return;
  drawn = state;
  const t = words();
  document.documentElement.lang = chat.language === "hinglish" ? "hi-Latn" : chat.language || "en";
  $("order").textContent = [chat.brand, chat.item].filter(Boolean).join(" · ");

  const nodes = [];
  let last = "";
  for (const m of chat.messages) {
    const at = new Date(m.at);
    if (fmtDay.format(at) !== last) nodes.push(h("p", { class: "day" }, last = fmtDay.format(at)));
    nodes.push(h("div", { class: `msg ${m.from === "me" ? "out" : "in"} ${m.from === "team" ? "human" : ""}` },
      m.from === "team" && h("span", { class: "by" }, t.team),
      h("p", { dir: "auto" }, m.from === "me" ? m.text : withLinks(m.text)),
      h("span", { class: "by" }, h("time", { datetime: m.at }, fmtTime.format(at)))));
  }
  for (const item of waiting) {
    nodes.push(h("div", { class: `msg out ${item.failed ? "" : "sending"}` }, h("p", { dir: "auto" }, item.text),
      item.failed && h("button", { type: "button", class: "retry", onclick: () => send(item) }, t.retry)));
  }
  if (waiting.some((w) => !w.failed)) nodes.push(h("p", { class: "typing" }, t.typing));
  drawLines($("log"), nodes, toEnd);

  $("write").hidden = chat.opted_out;
  $("note").hidden = !chat.opted_out;
  $("note").textContent = chat.opted_out ? t.out : "";
  $("text").placeholder = t.write;
  $("text").setAttribute("aria-label", t.write);
  $("write").querySelector("button").textContent = t.send;
}

$("write").addEventListener("submit", (event) => {
  event.preventDefault();
  const text = $("text").value.trim();
  if (!text) return;
  $("text").value = "";
  const item = { text, failed: false };
  waiting.push(item);
  send(item);
});
$("text").addEventListener("keydown", sendOnEnter);
document.addEventListener("visibilitychange", poll);
poll();
