"use strict";
/* What the codes of the TMS and the agent are called on screen. For the console, the metrics and the demo. */

const REASON = {
  CUSTOMER_NOT_REACHABLE: "Not reachable", ADDRESS_ISSUE: "Address issue", COD_NOT_READY: "Cash not ready",
  CUSTOMER_REFUSED: "Refused", FUTURE_DELIVERY_REQUESTED: "Asked for later",
};
const LANGUAGE = { en: "English", hi: "Hindi", hinglish: "Hinglish", ta: "Tamil" };
const words = (code) => (code ? String(code).replace(/[_:]+/g, " ").toLowerCase() : "");
const sentence = (code) => { const w = words(code); return w.charAt(0).toUpperCase() + w.slice(1); };
