/* Einmaliger Hinweis auf den neuen Lern-Kompass. „Später“ oder Escape merkt sich der Server,
   „Lern-Kompass öffnen“ ebenso (beim Aufruf von /kompass). Danach erscheint der Hinweis nicht mehr. */
(function () {
  "use strict";
  var dlg = document.querySelector("[data-neu-kompass]");
  if (!dlg) return;
  var meta = document.querySelector('meta[name="csrf"]');
  var gesehen = function () {
    try {
      fetch(dlg.getAttribute("data-url") || "/api/kompass-gesehen", { method: "POST", credentials: "same-origin", keepalive: true,
        headers: { "X-CSRF": meta ? meta.content : "", "Content-Type": "application/json" }, body: "{}" });
    } catch (e) { /* nicht schlimm: dann kommt der Hinweis beim nächsten Mal noch einmal */ }
  };
  var zu = function () { gesehen(); if (dlg.close) dlg.close(); else dlg.removeAttribute("open"); };
  dlg.querySelector("[data-neu-spaeter]").addEventListener("click", zu);
  dlg.addEventListener("cancel", gesehen);
  var auf = function () { if (dlg.showModal) dlg.showModal(); else dlg.setAttribute("open", ""); };
  setTimeout(auf, 600);
})();
