/* Bewegte Profilbilder (aus GIF oder Video): Wird das Bild zum ersten Mal sichtbar, läuft die Animation
   einmal ab, danach steht wieder das normale Profilbild da. Antippen oder Anklicken spielt sie erneut einmal ab.
   Automatisch läuft jede Animation nur einmal pro Browser-Sitzung (sonst bei jedem Seitenwechsel im Kopf).
   Das kleine Video (240 px, ohne Ton) wird erst geladen, wenn es gebraucht wird. Bei „Bewegung reduzieren“
   und im Datensparmodus läuft es nur auf Antippen. */
(function () {
  "use strict";
  var vids = [].slice.call(document.querySelectorAll("video[data-anim]"));
  if (!vids.length) return;
  var still = window.matchMedia ? matchMedia("(prefers-reduced-motion: reduce)") : null;
  var conn = navigator.connection;
  var KEY = "quizboerse-avatar-gespielt";
  var played = {};
  try { played = JSON.parse(sessionStorage.getItem(KEY) || "{}") || {}; } catch (e) { played = {}; }
  var before = Object.assign({}, played);     // was vor dieser Seite schon lief, startet hier nicht von selbst

  function mark(url) {
    played[url] = 1;
    try { sessionStorage.setItem(KEY, JSON.stringify(played)); } catch (e) { /* privater Modus */ }
  }
  function rest(v) {
    // zurück zum Standbild: ohne Quelle zeigt das Video wieder sein Vorschaubild (das Profilbild)
    v.classList.remove("spielt");
    if (!v.paused) v.pause();
    if (v.getAttribute("src")) { v.removeAttribute("src"); v.load(); }
  }
  function play(v) {
    v.classList.add("spielt");
    v.muted = true;                 // iOS spielt nur stumme Videos ohne Weiteres ab
    if (!v.getAttribute("src")) { v.preload = "auto"; v.src = v.dataset.anim; }
    try { v.currentTime = 0; } catch (e) { /* noch keine Daten */ }
    var p = v.play();
    if (p && p.catch) p.catch(function () { rest(v); });   // z. B. Stromsparmodus: Standbild bleibt
  }
  function auto() { return !(still && still.matches) && !(conn && conn.saveData) && !document.hidden; }

  vids.forEach(function (v) {
    v.addEventListener("ended", function () { rest(v); });
    v.addEventListener("error", function () { rest(v); });
    v.addEventListener("click", function () { if (!v.classList.contains("spielt")) play(v); });
  });

  if ("IntersectionObserver" in window) {
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (e) {
        var v = e.target, url = v.dataset.anim;
        if (e.isIntersecting) {
          if (!v.dataset.gestartet && !before[url] && auto()) {
            v.dataset.gestartet = "1";
            mark(url);
            play(v);
          }
        } else if (v.classList.contains("spielt")) {
          rest(v);                    // aus dem Bild gescrollt: anhalten
        }
      });
    }, { threshold: 0.5 });
    vids.forEach(function (v) { io.observe(v); });
  }
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) vids.forEach(function (v) { if (v.classList.contains("spielt")) rest(v); });
  });
})();
