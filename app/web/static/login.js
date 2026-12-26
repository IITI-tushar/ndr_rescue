"use strict";
const form = document.getElementById("login");
const error = document.getElementById("error");
const next = new URLSearchParams(location.search).get("next");

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = form.querySelector("button");
  button.disabled = true;
  error.textContent = "";
  try {
    const res = await fetch("/console/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: document.getElementById("password").value }),
    });
    if (res.ok) {
      location.replace(["/demo", "/console/metrics"].includes(next) ? next : "/console"); // never to another site
      return;
    }
    const body = await res.json().catch(() => ({}));
    error.textContent = typeof body.detail === "string" ? body.detail : "Could not log in. Try again.";
  } catch {
    error.textContent = "The server did not answer. Try again.";
  }
  button.disabled = false;
});
