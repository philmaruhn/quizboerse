/* Fortschrittsbalken der Quiz-Karten: Breite aus data-w (CSP erlaubt keine style-Attribute). */
(function () {
  "use strict";
  for (var el of document.querySelectorAll("[data-w]")) el.style.width = Math.max(0, Math.min(100, +el.dataset.w || 0)) + "%";
})();
