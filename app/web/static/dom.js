"use strict";
/* Shared by the console and the customer's chat. */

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

/** Enter sends, Shift+Enter makes a new line. Not while an input method is composing (Hindi, Tamil). */
function sendOnEnter(event) {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
  event.preventDefault();
  event.target.form.requestSubmit();
}

/** Redraws a chat. The box is a column-reverse scroller (.lines-box in the CSS): the browser itself keeps the newest
    message in view when the box or the text changes size. 0 is the end, and scrolling up is negative. */
function drawLines(box, nodes, toEnd = false) {
  const { scrollTop, scrollHeight } = box;
  box.firstElementChild.replaceChildren(...nodes);
  box.scrollTop = toEnd || scrollTop > -60 ? 0 : scrollTop - (box.scrollHeight - scrollHeight); // else stay on the same line
}
