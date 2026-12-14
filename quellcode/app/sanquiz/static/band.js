/* Rotes Kopfband, reaktiv: fließende Linien, die dem Zeiger ausweichen, und ein laufendes EKG wie am Monitor.
   Bewegung (Maus, Antippen, Scrollen) lässt den Puls steigen, in Ruhe sinkt er wieder; jeder Herzschlag lässt
   die Linien kurz mitschwingen. Idee angelehnt an die Hintergrundlinien von hypemodding.de, eigenes Motiv.
   Läuft nur, solange das Band sichtbar ist; bei „Bewegung reduzieren“ bleibt die ruhende SVG-Linie stehen. */
(function () {
  "use strict";
  var band = document.querySelector(".band");
  if (!band || !window.requestAnimationFrame || !window.matchMedia) return;
  if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  var cv = document.createElement("canvas");
  var ctx = cv.getContext && cv.getContext("2d");
  if (!ctx) return;
  cv.className = "band-live";
  cv.setAttribute("aria-hidden", "true");
  band.appendChild(cv);
  band.classList.add("live");

  var dpr = Math.min(window.devicePixelRatio || 1, 2);
  var fine = matchMedia("(pointer: fine)").matches;
  var w = 0, h = 0, raf = 0, last = 0, t = 0;
  var mx = -9999, my = -9999, tx = -9999, ty = -9999;   // Zeiger (geglättet / Ziel), in Band-Koordinaten
  var energy = 0, lastMove = -1e9, beatKick = 0;
  var taps = [];                                        // Antippen am Handy: kurzer Stoß an der Stelle
  var phase = 0, bpm = 62;                              // Herzschlag
  var LINES = [
    { y: .22, amp: 26, freq: 1.1, speed: .05, ph: 0.0, width: 1.2, alpha: .20 },
    { y: .40, amp: 38, freq: .75, speed: .035, ph: 1.9, width: .9, alpha: .12 },
    { y: .62, amp: 30, freq: 1.4, speed: .045, ph: 3.3, width: 1.4, alpha: .18 },
    { y: .84, amp: 44, freq: .65, speed: .03, ph: 4.6, width: 1.0, alpha: .10 }
  ];
  // EKG-Monitor: Puffer mit y-Werten je Spalte, ein Schreibkopf läuft von links nach rechts
  var STEP = 3, buf = [], head = 0, ex0 = 0, ex1 = 0, base = 0, amp = 0;

  function resize() {
    var r = band.getBoundingClientRect();
    var nw = Math.max(1, Math.round(r.width)), nh = Math.max(1, Math.round(r.height));
    if (nw === w && nh === h && buf.length) return;
    var keep = nw === w && buf.length;                  // nur die Höhe geändert (z. B. Adressleiste am Handy): EKG behalten
    w = nw; h = nh;
    cv.width = Math.round(w * dpr);
    cv.height = Math.round(h * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (keep) return;
    var phone = w < 720;
    ex0 = Math.round(w * (phone ? 0.58 : 0.56));
    ex1 = w + 10;
    base = phone ? 112 : 190;
    amp = phone ? 40 : 74;
    var n = Math.ceil((ex1 - ex0) / STEP) + 1;
    buf = new Array(n).fill(null);
    head = 0;
    prefill();
  }
  // Beim Laden schon eine volle Kurve zeigen, nicht mit leerem Monitor beginnen
  function prefill() {
    var steps = Math.ceil((ex1 - ex0) / (w < 720 ? 120 : 170) * 60) + 30;
    for (var k = 0; k < steps; k++) { advanceEcg(1 / 60); phase = (phase + bpm / 3600) % 1; }
  }

  // Ein Herzschlag (PQRST), p von 0 bis 1
  function g(p, c, s) { var d = (p - c) / s; return Math.exp(-d * d / 2); }
  function ecg(p) {
    return 0.12 * g(p, 0.16, 0.03) - 0.12 * g(p, 0.285, 0.009) + 1.0 * g(p, 0.31, 0.009)
      - 0.28 * g(p, 0.335, 0.011) + 0.24 * g(p, 0.54, 0.045);
  }

  function lineY(L, x, sc) {
    var u = x / w;
    return L.y * h - sc
      + Math.sin(u * Math.PI * 2 * L.freq + t * L.speed * 6.283 + L.ph) * L.amp
      + Math.sin(u * Math.PI * 5 * L.freq - t * L.speed * 4 + L.ph * 2) * L.amp * 0.18;
  }
  function soft(v) { v = Math.max(-8, Math.min(8, v)); var e = Math.exp(2 * v); return (e - 1) / (e + 1); }

  function drawLines(sc) {
    var small = w < 720, step = small ? 16 : 12;
    for (var i = 0; i < LINES.length; i++) {
      var L = LINES[i];
      var pushY = 0;
      if (mx > -999) {
        var dist = lineY(L, mx, sc) - my;
        var vf = Math.exp(-dist * dist / (2 * 90 * 90));
        if (vf > 0.003) pushY = soft(dist / 28) * vf * (16 + 34 * energy);
      }
      ctx.beginPath();
      for (var x = -20; x <= w + 20; x += step) {
        var y = lineY(L, x, sc);
        if (pushY) { var dx = x - mx; y += pushY * Math.exp(-dx * dx / (2 * 130 * 130)); }
        for (var k = 0; k < taps.length; k++) {
          var tp = taps[k], ddx = x - tp.x;
          y += Math.sin(ddx / 22 - tp.age * 9) * 14 * tp.life * Math.exp(-ddx * ddx / (2 * 120 * 120)) * Math.exp(-Math.pow((L.y * h - tp.y) / 120, 2));
        }
        y += Math.sin(x / 40 + i) * 5 * beatKick * L.alpha * 5;   // Herzschlag läuft durch die Linien
        if (x === -20) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      }
      var a = L.alpha * (small ? 0.8 : 1);
      var grad = ctx.createLinearGradient(0, 0, w, 0);
      grad.addColorStop(0, "rgba(255,255,255,0)");
      grad.addColorStop(0.25, "rgba(255,255,255," + a + ")");
      grad.addColorStop(0.8, "rgba(255,255,255," + (a * 0.8).toFixed(3) + ")");
      grad.addColorStop(1, "rgba(255,255,255,0)");
      ctx.strokeStyle = grad;
      ctx.lineWidth = L.width;
      ctx.stroke();
    }
  }

  function advanceEcg(dt) {
    var speed = (w < 720 ? 120 : 170);                  // Pixel pro Sekunde
    var cols = buf.length, adv = speed * dt / STEP;
    var target = head + adv;
    for (var c = Math.floor(head) + 1; c <= Math.floor(target); c++) {
      var i = c % cols;
      var frac = (c - head) / Math.max(adv, 1e-6);
      var p = (phase + frac * dt * bpm / 60) % 1;
      buf[i] = base - ecg(p) * amp * (0.9 + 0.25 * energy);
      buf[(i + 1) % cols] = null;                       // Lücke vor dem Schreibkopf, wie am Monitor
      buf[(i + 2) % cols] = null;
    }
    head = target % cols;
  }

  function drawEcg(sc) {
    var cols = buf.length, hd = Math.floor(head);
    ctx.lineWidth = w < 720 ? 1.8 : 2.2;
    ctx.lineJoin = "round";
    ctx.lineCap = "butt";                               // Teilstücke stoßen aneinander, keine hellen Punkte an den Nähten
    ctx.globalCompositeOperation = "source-over";
    // ältere Teile blasser: in Abschnitten zeichnen
    var SEG = 12;
    for (var s = 0; s < cols; s += SEG) {
      ctx.beginPath();
      var started = false;
      for (var j = s; j <= Math.min(s + SEG, cols - 1); j++) {
        var i = (hd + 1 + j) % cols, y = buf[i];
        if (i === 0) started = false;                     // rechter Rand -> links weiter, nicht quer verbinden
        if (y === null || y === undefined) { started = false; continue; }
        var x = ex0 + i * STEP;
        if (!started) { ctx.moveTo(x, y - sc); started = true; } else ctx.lineTo(x, y - sc);
      }
      var age = 1 - s / cols;                           // 1 = alt, 0 = frisch
      ctx.strokeStyle = "rgba(255,255,255," + (0.16 + 0.5 * (1 - age)).toFixed(3) + ")";
      ctx.stroke();
    }
    // leuchtender Schreibkopf
    var y0 = buf[hd];
    if (y0 !== null && y0 !== undefined) {
      var hx = ex0 + hd * STEP, hy = y0 - sc;
      var glow = ctx.createRadialGradient(hx, hy, 0, hx, hy, 26);
      glow.addColorStop(0, "rgba(255,255,255,.75)");
      glow.addColorStop(0.35, "rgba(255,220,225,.25)");
      glow.addColorStop(1, "rgba(255,220,225,0)");
      ctx.fillStyle = glow;
      ctx.beginPath(); ctx.arc(hx, hy, 26, 0, 6.2832); ctx.fill();
      ctx.fillStyle = "#fff";
      ctx.beginPath(); ctx.arc(hx, hy, 2.6, 0, 6.2832); ctx.fill();
    }
    ctx.globalCompositeOperation = "lighter";
  }

  function frame(now) {
    raf = 0;
    var dt = Math.min(0.05, Math.max(0.001, (now - (last || now - 16)) / 1000));
    last = now;
    t += dt;
    mx += (tx - mx) * 0.08;
    my += (ty - my) * 0.08;
    energy += ((now - lastMove < 1600 ? 1 : 0) - energy) * (now - lastMove < 1600 ? 0.05 : 0.008);
    bpm += ((60 + 55 * energy) - bpm) * 0.02;
    advanceEcg(dt);                                     // schreibt ab der Phase zu Beginn dieses Frames
    var before = phase;
    phase = (phase + dt * bpm / 60) % 1;
    if (before < 0.31 && phase >= 0.31 || before > phase && phase >= 0.31) beatKick = 1;   // R-Zacke
    beatKick *= Math.pow(0.02, dt);
    for (var k = taps.length - 1; k >= 0; k--) {
      taps[k].age += dt; taps[k].life = Math.max(0, 1 - taps[k].age / 1.4);
      if (!taps[k].life) taps.splice(k, 1);
    }
    var sc = (window.scrollY || window.pageYOffset || 0) * 0.35;   // Parallaxe beim Scrollen
    ctx.clearRect(0, 0, w, h);
    ctx.globalCompositeOperation = "lighter";
    drawLines(sc);
    drawEcg(sc * 0.6);
    if (mx > -999 && energy > 0.02 && fine) {           // weicher Lichtfleck unter dem Zeiger
      var hg = ctx.createRadialGradient(mx, my, 0, mx, my, 220);
      hg.addColorStop(0, "rgba(255,210,215," + (0.16 * energy).toFixed(3) + ")");
      hg.addColorStop(1, "rgba(255,210,215,0)");
      ctx.fillStyle = hg;
      ctx.fillRect(mx - 220, my - 220, 440, 440);
    }
    ctx.globalCompositeOperation = "source-over";
    if (!band.classList.contains("ready")) band.classList.add("ready");   // erst jetzt einblenden
    if (visible()) raf = requestAnimationFrame(frame);
  }
  function visible() {
    return !document.hidden && (window.scrollY || window.pageYOffset || 0) < h + 40;
  }
  function kick() { if (!raf && visible()) { last = 0; raf = requestAnimationFrame(frame); } }

  function bandXY(e) {
    var r = band.getBoundingClientRect();
    return [e.clientX - r.left, e.clientY - r.top];
  }
  document.addEventListener("pointermove", function (e) {
    if (e.pointerType !== "mouse" && e.pointerType !== "pen") return;
    var p = bandXY(e);
    tx = p[0]; ty = p[1];
    if (mx < -999) { mx = tx; my = ty; }
    if (ty < h) lastMove = performance.now();
    kick();
  }, { passive: true });
  document.addEventListener("pointerdown", function (e) {
    var p = bandXY(e);
    lastMove = performance.now();
    if (p[1] < h) {
      taps.push({ x: p[0], y: p[1], age: 0, life: 1 });
      if (taps.length > 4) taps.shift();
      beatKick = 1;
    }
    kick();
  }, { passive: true });
  window.addEventListener("scroll", function () { lastMove = performance.now() - 900; kick(); }, { passive: true });
  window.addEventListener("resize", function () { resize(); kick(); });
  document.addEventListener("visibilitychange", kick);
  if (window.ResizeObserver) new ResizeObserver(function () { resize(); kick(); }).observe(band);
  resize();
  kick();
})();
