(() => {
"use strict";
const CSRF = (document.querySelector('meta[name="csrf"]') || {}).content || "";
const RPID = document.body.dataset.rpid || "";

const b64u = buf => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const unb64u = s => Uint8Array.from(atob(s.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((s.length + 3) % 4)), c => c.charCodeAt(0));

async function post(url, body) {
  const r = await fetch(url, {method: "POST", credentials: "same-origin",
    headers: {"Content-Type": "application/json", "X-CSRF": CSRF}, body: JSON.stringify(body || {})});
  let data = {};
  try { data = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error(data.error || "Fehler " + r.status);
  return data;
}

const pkPossible = !!(window.PublicKeyCredential && navigator.credentials && window.isSecureContext && RPID &&
  (location.hostname === RPID || location.hostname.endsWith("." + RPID)));

function showError(msg) {
  const box = document.querySelector("[data-pk-error]");
  if (box) { box.textContent = msg; box.hidden = false; } else alert(msg);
}
function friendly(e) {
  if (e && e.name === "NotAllowedError") return "Abgebrochen oder Zeit abgelaufen. Bitte noch einmal versuchen.";
  if (e && e.name === "InvalidStateError") return "Auf diesem Gerät gibt es schon einen Passkey für dein Konto.";
  if (e && e.name === "SecurityError") return "Passkeys gehen nur über die sichere Adresse dieser Website.";
  return (e && e.message) || "Unbekannter Fehler.";
}

async function registerPasskey(btn) {
  btn.disabled = true;
  try {
    const {challengeId, publicKey: o} = await post("/api/passkey/register/options");
    o.challenge = unb64u(o.challenge);
    o.user.id = unb64u(o.user.id);
    o.excludeCredentials = (o.excludeCredentials || []).map(c => ({...c, id: unb64u(c.id)}));
    const cred = await navigator.credentials.create({publicKey: o});
    const r = cred.response;
    await post("/api/passkey/register/verify", {challengeId, credential: {
      id: cred.id, rawId: b64u(cred.rawId), type: cred.type,
      response: {clientDataJSON: b64u(r.clientDataJSON), attestationObject: b64u(r.attestationObject)}}});
    location.reload();
  } catch (e) { showError(friendly(e)); btn.disabled = false; }
}

async function loginPasskey(btn) {
  btn.disabled = true;
  try {
    const {challengeId, publicKey: o} = await post("/api/passkey/login/options");
    o.challenge = unb64u(o.challenge);
    o.allowCredentials = [];
    const cred = await navigator.credentials.get({publicKey: o});
    const r = cred.response;
    const weiter = new URLSearchParams(location.search).get("weiter") || "";
    const res = await post("/api/passkey/login/verify", {challengeId, weiter, credential: {
      id: cred.id, rawId: b64u(cred.rawId), type: cred.type,
      response: {clientDataJSON: b64u(r.clientDataJSON), authenticatorData: b64u(r.authenticatorData),
                 signature: b64u(r.signature), userHandle: r.userHandle ? b64u(r.userHandle) : null}}});
    location.href = res.redirect || "/";
  } catch (e) { showError(friendly(e)); btn.disabled = false; }
}

for (const b of document.querySelectorAll("[data-pk-register]")) {
  if (!pkPossible) { b.disabled = true; continue; }
  b.addEventListener("click", () => registerPasskey(b));
}
for (const b of document.querySelectorAll("[data-pk-login]")) b.addEventListener("click", () => loginPasskey(b));
if (!pkPossible) {
  for (const el of document.querySelectorAll("[data-pk-only]")) el.hidden = true;
  for (const el of document.querySelectorAll("[data-pk-hint]")) el.hidden = false;
}

/* Kopieren */
async function copyText(text, btn) {
  try { await navigator.clipboard.writeText(text); }
  catch (e) {
    const ta = document.createElement("textarea");
    ta.value = text; document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); } catch (e2) {}
    ta.remove();
  }
  const old = btn.textContent; btn.textContent = "Kopiert ✓";
  setTimeout(() => { btn.textContent = old; }, 1600);
}
for (const b of document.querySelectorAll("[data-copy]")) b.addEventListener("click", () => {
  const inp = document.getElementById(b.dataset.copy); if (inp) { inp.select(); copyText(inp.value, b); }
});
for (const b of document.querySelectorAll("[data-copy-list]")) b.addEventListener("click", () => {
  const list = document.getElementById(b.dataset.copyList);
  if (list) copyText([...list.querySelectorAll("li")].map(li => li.textContent.trim()).join("\n"), b);
});
for (const b of document.querySelectorAll("[data-print]")) b.addEventListener("click", () => window.print());
for (const inp of document.querySelectorAll(".linkbox input")) inp.addEventListener("focus", () => inp.select());

/* Rückfragen vor dem Löschen */
for (const f of [...document.forms].filter(f => f.dataset.confirm || f.querySelector("[data-confirm]"))) f.addEventListener("submit", e => {
  const msg = (e.submitter && e.submitter.dataset.confirm) || f.dataset.confirm;
  if (msg && !confirm(msg)) e.preventDefault();
});

/* Einladungsformular: Felder je nach Art */
const kind = document.querySelector("[data-kind]");
if (kind) {
  const sync = () => {
    const v = (kind.querySelector("input:checked") || {}).value;
    for (const el of document.querySelectorAll("[data-kind-hint],[data-kind-field]"))
      el.hidden = (el.dataset.kindHint || el.dataset.kindField) !== v;
    const grp = document.getElementById("grp");
    if (grp) grp.required = v === "group";
  };
  kind.addEventListener("change", sync); sync();
}
})();

/* E-Mail-Versand: Port und Verschlüsselung passend halten (465 = SSL/TLS, 587 = STARTTLS) */
const sec = document.getElementById("smtp_security"), port = document.getElementById("smtp_port");
if (sec && port) {
  const std = { starttls: "587", ssl: "465", none: "25" };
  sec.addEventListener("change", () => { if (!port.value || Object.values(std).includes(port.value)) port.value = std[sec.value]; });
  port.addEventListener("change", () => { if (port.value === "465") sec.value = "ssl"; else if (port.value === "587") sec.value = "starttls"; });
}
