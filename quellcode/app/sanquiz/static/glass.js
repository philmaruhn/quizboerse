/* Handy-Ansicht: Tab-Leiste mit Liquid-Glass-Linse (wie iOS 26).
   Drücken hebt die Linse als Lupe aus der Leiste, sie folgt dem Finger (je schneller, desto breiter) und federt beim
   Loslassen in den Tab; kurzes Tippen schickt sie als Tropfen hinüber. In Ruhe setzt CSS die Linse unter den gewählten
   Tab (Klasse atN); nur während der Bewegung setzen Federn Inline-Styles (per CSSOM, also mit der CSP verträglich).
   Weil jeder Tab eine eigene Seite ist, merkt sich die Leiste beim Verlassen der Seite, wo die Linse gerade war
   (Position, Hub, Tempo), und die neue Seite lässt sie genau von dort weitergleiten – kein Zurückspringen, auch wenn
   die neue Seite länger lädt und die Linse schon angekommen war. */
(function () {
  "use strict";
  var bar = document.querySelector(".tabbar");
  if (!bar || !window.matchMedia || !window.requestAnimationFrame) return;
  var lensEl = bar.querySelector(".lens");
  var copyEl = lensEl && lensEl.querySelector(".lens-copy");
  if (!copyEl) return;

  var PAD = 4, KEY = "sq.tab";
  var phone = matchMedia("(max-width: 719px)");
  var reduced = matchMedia("(prefers-reduced-motion: reduce)");
  var tabs = function () { return Array.prototype.filter.call(bar.children, function (el) { return el.matches("a.tab"); }); };
  var current = function () { return tabs().findIndex(function (t) { return t.classList.contains("on"); }); };
  var initial = current();

  var L = { x: 0, v: 0, to: 0, l: 0, lv: 0, lto: 0, raf: 0, last: 0, d: null, gestureAt: 0, copyIdx: -1, moving: false };
  var drag = null, liftTimer = 0, navTimer = 0, leaving = false, navHref = null;
  // Seitenwechsel erst, wenn die Linse ganz zur Ruhe gekommen ist (spätestens nach NAV_MAX ms). Grund (Videos vom Menschen):
  // Während die neue Seite lädt bzw. erscheint, friert Safari das Bild ein – lief die Linse da noch, blieb sie stehen und
  // sprang danach. Liegt sie schon am Ziel, sehen alte und neue Seite in der Tab-Leiste gleich aus: kein Hänger.
  var NAV_MAX = 650;

  function dims() {
    var w = bar.clientWidth, h = bar.clientHeight, n = tabs().length || 1, tw = (w - 2 * PAD) / n;
    return {
      w: w, h: h, n: n, tw: tw,
      center: function (i) { return PAD + tw * (i + 0.5); },
      index: function (x) { return Math.max(0, Math.min(n - 1, Math.floor((x - PAD) / tw))); }
    };
  }

  // Lupe: frische Kopie der Tabs, ohne Links und Zustände
  function clone() {
    var copies = tabs().map(function (t) {
      var c = t.cloneNode(true);
      c.removeAttribute("href");
      c.removeAttribute("aria-current");
      c.classList.remove("on");
      return c;
    });
    copyEl.textContent = "";
    copies.forEach(function (c) { copyEl.appendChild(c); });
    L.copyIdx = -1;
  }

  function paint() {
    var d = L.d, up = Math.max(0, L.l);
    var stretch = Math.min(0.55, Math.abs(L.v) / 2200) * d.tw;
    var w = d.tw + d.tw * 0.34 * L.l + stretch;
    var h = d.h - 2 * PAD + 20 * L.l - stretch * 0.12;
    var left = L.x - w / 2, top = d.h / 2 - h / 2;
    var s = lensEl.style;
    s.transition = "none"; s.left = "0px"; s.top = "0px"; s.bottom = "auto";
    s.width = w + "px"; s.height = h + "px"; s.transform = "translate(" + left + "px, " + top + "px)";
    lensEl.classList.toggle("up", up > 0.03);
    var c = copyEl.style;
    c.width = d.w + "px"; c.height = d.h + "px";
    c.transformOrigin = L.x + "px " + d.h / 2 + "px";
    c.transform = "translate(" + -left + "px, " + -top + "px) scale(" + (1 + 0.2 * up) + ")";
    // in der Kopie zeigt der Tab unter der Linsenmitte schon die Auswahl
    var i = d.index(L.x);
    if (i !== L.copyIdx) {
      Array.prototype.forEach.call(copyEl.children, function (el, k) { el.classList.toggle("on", k === i); });
      L.copyIdx = i;
    }
  }

  // zur neuen Seite – erst wenn die Linse (fast) angekommen ist, damit sie nie mitten im Weg stehen bleibt
  function go() {
    clearTimeout(navTimer);
    if (!navHref) return;
    var h = navHref;
    navHref = null;
    location.href = h;
  }

  function rest() {
    if (navHref) go();
    cancelAnimationFrame(L.raf);
    L.raf = 0; L.moving = false;
    // Übergabe an CSS ohne Übergang (sonst springt die Linse 4 px und gleitet 0,3 s zurück)
    lensEl.classList.add("snap");
    lensEl.removeAttribute("style");
    copyEl.removeAttribute("style");
    lensEl.classList.remove("up");
    void lensEl.offsetWidth;
    lensEl.classList.remove("snap");
    bar.classList.remove("lens-moving");
  }

  function frame(now) {
    L.raf = 0;
    var dt = Math.min(0.034, Math.max(0.001, (now - (L.last || now - 16)) / 1000));
    L.last = now;
    // beim Tab-Wechsel straffer: in ~0,2 s da und abgesetzt, kaum Überschwingen – dann wechselt die Seite
    var kx = drag ? (drag.moved ? 900 : 500) : leaving ? 900 : 320;
    var zx = drag ? (drag.moved ? 0.9 : 0.8) : leaving ? 0.9 : 0.68;
    var kl = leaving && !drag ? 1100 : 520, zl = leaving && !drag ? 0.95 : 0.5;
    for (var k = 0; k < 4; k++) {
      var st = dt / 4;
      L.v += (kx * (L.to - L.x) - 2 * zx * Math.sqrt(kx) * L.v) * st;
      L.x += L.v * st;
      L.lv += (kl * (L.lto - L.l) - 2 * zl * Math.sqrt(kl) * L.lv) * st;
      L.l += L.lv * st;
    }
    paint();
    if (navHref && !drag) {
      var gap = Math.abs(L.to - L.x);
      if (gap < 0.3 * L.d.tw && L.lto > 0) { clearTimeout(liftTimer); L.lto = 0; }    // vor dem Ziel absetzen
      if (gap < 3 && Math.abs(L.v) < 120 && L.l < 0.03) go();    // ganz abgesetzt (ohne Lupen-Look), dann wechseln
    }
    if (!drag && Math.abs(L.to - L.x) < 0.4 && Math.abs(L.v) < 8 && Math.abs(L.lto - L.l) < 0.01 && Math.abs(L.lv) < 0.08) return rest();
    L.raf = requestAnimationFrame(frame);
  }

  function start() {
    if (!L.moving) { L.moving = true; bar.classList.add("lens-moving"); }
    if (!L.raf) { L.last = 0; L.raf = requestAnimationFrame(frame); }
  }

  // Ziel unter dem Finger; über die äußeren Tabs hinaus nur ein wenig (Gummiband)
  function aim(x) {
    var d = L.d, lo = d.center(0), hi = d.center(d.n - 1), max = 0.3 * d.tw;
    if (x < lo) return lo - Math.min(max, (lo - x) * 0.35);
    if (x > hi) return hi + Math.min(max, (x - hi) * 0.35);
    return x;
  }
  function localX(e) { return e.clientX - bar.getBoundingClientRect().left; }

  function mark(i) {
    tabs().forEach(function (t, k) {
      t.classList.toggle("on", k === i);
      if (k === i) t.setAttribute("aria-current", "page"); else t.removeAttribute("aria-current");
    });
    bar.className = bar.className.replace(/\bat\d+\b/g, "").trim() + (i >= 0 ? " at" + i : "");
  }

  function choose(i) {
    var t = tabs()[i], cur = current();
    if (!t) return;
    if (i === cur) { window.scrollTo({ top: 0, behavior: reduced.matches ? "auto" : "smooth" }); return; }
    try { sessionStorage.setItem(KEY, JSON.stringify({ f: cur, n: tabs().length, at: Date.now() })); } catch (e) { /* privat */ }
    leaving = true;
    mark(i);
    // die Linse ist schon unterwegs; gewechselt wird, wenn sie fast da ist (frame), die neue Seite gleitet nahtlos weiter
    navHref = t.href;
    clearTimeout(navTimer);
    navTimer = setTimeout(go, NAV_MAX);
  }

  function onDown(e) {
    if (!phone.matches || reduced.matches || e.button !== 0 || drag) return;
    L.d = dims();
    if (!L.moving) { L.x = L.d.center(Math.max(0, current())); L.v = 0; L.l = 0; L.lv = 0; }
    clone();
    var x = localX(e);
    drag = { id: e.pointerId, x0: e.clientX, x: x, moved: false, t0: performance.now() };
    L.to = aim(x); L.lto = 1;
    clearTimeout(liftTimer);
    try { bar.setPointerCapture(e.pointerId); } catch (err) { /* egal */ }
    bar.classList.add("press");
    start();
  }
  function onMove(e) {
    if (!drag || e.pointerId !== drag.id) return;
    if (!drag.moved && Math.abs(e.clientX - drag.x0) > 8) drag.moved = true;
    drag.x = localX(e);
    L.to = aim(drag.x);
  }
  function finish(e, cancel) {
    if (!drag || e.pointerId !== drag.id) return;
    var g = drag;
    drag = null;
    bar.classList.remove("press");
    L.gestureAt = Date.now();
    var d = L.d, i = cancel ? Math.max(0, current()) : d.index(g.x);
    L.to = d.center(i);
    var held = performance.now() - g.t0;
    // kurzes Tippen: Linse bleibt kurz angehoben und fliegt als Tropfen hinüber
    if (held < 220) liftTimer = setTimeout(function () { if (!drag) L.lto = 0; }, 220 - held);
    else L.lto = 0;
    start();
    if (!cancel) choose(i);
  }
  // den Klick direkt nach einer Geste ignorieren (gewählt wird in finish); Tastatur-Klicks (detail 0) gehen normal
  function onClick(e) {
    if (phone.matches && Date.now() - L.gestureAt < 700 && e.detail !== 0) e.preventDefault();
  }

  // Seite wird verlassen: Stand der Linse für die neue Seite festhalten (in Tab-Breiten, unabhängig von der Pixelbreite)
  function leave() {
    if (!leaving || !L.d) return;
    var st = { f: (L.x - PAD) / L.d.tw - 0.5, v: L.v / L.d.tw, l: L.l, lv: L.lv, n: L.d.n, at: Date.now() };
    try { sessionStorage.setItem(KEY, JSON.stringify(st)); } catch (e) { /* privat */ }
  }

  // neue Seite: Linse gleitet von dort weiter, wo sie auf der alten Seite war
  function arrive() {
    var st = null;
    try { st = JSON.parse(sessionStorage.getItem(KEY) || "null"); sessionStorage.removeItem(KEY); } catch (e) { st = null; }
    if (typeof st === "number") st = { f: st, n: tabs().length };       // altes Format (nur Tab-Nummer)
    var to = current();
    if (!st || typeof st.f !== "number" || !phone.matches || reduced.matches || to < 0) return;
    if (st.n !== tabs().length || (st.at && Date.now() - st.at > 4000)) return;
    var fresh = typeof st.l === "number";
    if (Math.abs(st.f - to) < 0.1 && (!fresh || Math.abs(st.l) < 0.2)) return;     // schon angekommen: nichts bewegen
    L.d = dims();
    L.x = PAD + L.d.tw * (st.f + 0.5); L.to = L.d.center(to); L.lto = 0;
    if (fresh) { L.v = (st.v || 0) * L.d.tw; L.l = st.l; L.lv = st.lv || 0; }
    else { L.v = 0; L.l = 0.35; L.lv = 2.4; }                          // nur Tab bekannt: kleiner Hüpfer
    clone();
    paint();
    start();
  }

  bar.addEventListener("pointerdown", onDown);
  bar.addEventListener("pointermove", onMove);
  bar.addEventListener("pointerup", function (e) { finish(e, false); });
  // iOS bricht lange Gesten manchmal ab: war schon gezogen, gilt die letzte Position
  bar.addEventListener("pointercancel", function (e) { finish(e, !(drag && drag.id === e.pointerId && drag.moved)); });
  bar.addEventListener("click", onClick, true);
  bar.addEventListener("contextmenu", function (e) { if (phone.matches) e.preventDefault(); });
  // zurück aus dem Verlauf (bfcache): ursprünglichen Tab wiederherstellen
  window.addEventListener("pagehide", leave);
  window.addEventListener("pageshow", function (e) {
    if (!e.persisted) return;
    clearTimeout(navTimer); navHref = null; drag = null; leaving = false; bar.classList.remove("press");
    rest(); mark(initial);
  });
  arrive();
})();

/* Konto-Menü oben rechts (details/summary): schließt bei Klick daneben und mit Escape */
(function () {
  "use strict";
  var m = document.querySelector("[data-menu]");
  if (!m) return;
  document.addEventListener("click", function (e) { if (m.open && !m.contains(e.target)) m.open = false; });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && m.open) { m.open = false; m.querySelector("summary").focus(); }
  });
})();
