/* Profilbild: zwei Felder im selben Formular – das Foto (Pflicht) und optional eine Animation (GIF oder Video).
   Nach der Auswahl erscheint ein Dialog mit Vorschau, Haftungshinweis und Bestätigung.
   Fotos werden im Browser quadratisch zugeschnitten und verkleinert; der Server prüft und verkleinert trotzdem
   selbst (und entfernt Metadaten). Klappt hier etwas nicht, wird einfach die Originaldatei gesendet.
   GIFs und Videos gehen unverändert an den Server, der daraus ein kleines, tonloses Video macht
   (höchstens 30 Sekunden). Große Videos werden mit Fortschrittsanzeige hochgeladen. */
(function () {
  "use strict";
  var form = document.querySelector("[data-avatar-form]");
  if (!form) return;
  var inputs = [].slice.call(form.querySelectorAll("[data-avatar-input]"));
  var input = inputs[0];
  var dlg = form.querySelector("[data-avatar-dialog]");
  var img = form.querySelector("[data-avatar-preview]");
  var vid = form.querySelector("[data-avatar-preview-video]");
  var info = form.querySelector("[data-avatar-info]");
  var title = form.querySelector("[data-avatar-title]");
  var submit = form.querySelector("[data-avatar-submit]");
  var check = form.querySelector('input[name="ok_rights"]');
  var SIZE = 640, VIDEO_MAX = 95 * 1024 * 1024, IMAGE_MAX = 20 * 1024 * 1024, SECONDS = 30;
  var objectUrl = null, moving = false, busy = false;

  function setInfo(text, isErr) {
    if (!info) return;
    info.textContent = text || "";
    info.hidden = !text;
    info.classList.toggle("err", !!isErr);
    if (submit) submit.disabled = !!isErr;
  }
  function mb(n) { return (n / 1048576).toFixed(n < 10485760 ? 1 : 0).replace(".", ",") + " MB"; }

  function viaReader(file) {
    return new Promise(function (res, rej) {
      var r = new FileReader();
      r.onload = function () {
        var i = new Image();
        i.onload = function () { res(i); };
        i.onerror = rej;
        i.src = r.result;            // data:-URL, mit der CSP erlaubt
      };
      r.onerror = rej;
      r.readAsDataURL(file);
    });
  }
  function decode(file) {
    if (window.createImageBitmap) {
      return createImageBitmap(file, { imageOrientation: "from-image" }).catch(function () { return viaReader(file); });
    }
    return viaReader(file);
  }
  function prepare(file) {
    return decode(file).then(function (bmp) {
      var w = bmp.width, h = bmp.height, s = Math.min(w, h);
      var out = Math.min(SIZE, s);
      var c = document.createElement("canvas");
      c.width = c.height = out;
      var ctx = c.getContext("2d");
      ctx.fillStyle = "#fff";
      ctx.fillRect(0, 0, out, out);
      ctx.drawImage(bmp, (w - s) / 2, (h - s) * 0.42, s, s, 0, 0, out, out);
      img.src = c.toDataURL("image/jpeg", 0.9);
      img.hidden = false;
      c.toBlob(function (blob) {
        if (!blob || !window.DataTransfer) return;
        try {
          var dt = new DataTransfer();
          dt.items.add(new File([blob], "profilbild.jpg", { type: "image/jpeg" }));
          if (input && !input.hasAttribute("data-anim-input")) input.files = dt.files;
        } catch (e) { /* Original wird gesendet */ }
      }, "image/jpeg", 0.9);
    });
  }
  function previewMoving(file) {
    objectUrl = URL.createObjectURL(file);
    if (/^video\//.test(file.type)) {
      if (title) title.textContent = "Diese Animation hochladen?";
      if (file.size > VIDEO_MAX) {
        setInfo("Das Video ist " + mb(file.size) + " groß, erlaubt sind höchstens 95 MB. Kürze es oder nimm es in geringerer Auflösung auf.", true);
      } else {
        setInfo("Ohne Ton, " + mb(file.size) + ".");
      }
      vid.src = objectUrl;
      vid.hidden = false;
      vid.addEventListener("loadedmetadata", function () {
        if (file.size <= VIDEO_MAX && isFinite(vid.duration) && vid.duration > SECONDS + 0.5) {
          setInfo("Das Video ist " + Math.round(vid.duration) + " Sekunden lang. Verwendet werden die ersten 30 Sekunden, ohne Ton.");
        }
      }, { once: true });
      var p = vid.play();
      if (p && p.catch) p.catch(function () {});
    } else {
      if (title) title.textContent = "Diese Animation hochladen?";
      if (file.size > IMAGE_MAX) setInfo("Das GIF ist " + mb(file.size) + " groß, erlaubt sind höchstens 20 MB.", true);
      img.src = objectUrl;
      img.hidden = false;
    }
  }
  function clearPreview() {
    img.hidden = true;
    img.removeAttribute("src");
    vid.pause();
    vid.hidden = true;
    vid.removeAttribute("src");
    vid.load();
    if (objectUrl) { URL.revokeObjectURL(objectUrl); objectUrl = null; }
    if (title) title.textContent = "Dieses Bild hochladen?";
    setInfo("");
    if (check) check.checked = false;
    moving = false;
  }
  function reset() {
    inputs.forEach(function (i) { i.value = ""; i.disabled = false; });
    clearPreview();
  }

  inputs.forEach(function (el) { el.addEventListener("change", function () {
    var file = el.files && el.files[0];
    if (!file) return;
    input = el;
    // nur das gewählte Feld mitschicken
    inputs.forEach(function (i) { if (i !== el) { i.value = ""; i.disabled = true; } });
    clearPreview();
    moving = el.hasAttribute("data-anim-input");
    if (moving) previewMoving(file);
    else prepare(file).catch(function () { img.hidden = true; });
    if (dlg && dlg.showModal) dlg.showModal();
    else if (dlg) dlg.setAttribute("open", "");
  }); });
  form.querySelector("[data-avatar-cancel]").addEventListener("click", function () {
    if (busy) return;
    if (dlg.close) dlg.close(); else dlg.removeAttribute("open");
    reset();
  });
  // Escape schließt den Dialog: dann auch die Auswahl verwerfen (nicht während des Hochladens)
  dlg.addEventListener("cancel", function (e) { if (busy) e.preventDefault(); else reset(); });

  // Videos und GIFs mit Fortschrittsanzeige hochladen
  form.addEventListener("submit", function (e) {
    if (!moving || !window.XMLHttpRequest || !window.FormData || busy) return;
    if (check && !check.checked) return;
    e.preventDefault();
    busy = true;
    var label = submit.textContent;
    submit.disabled = true;
    submit.textContent = "Wird hochgeladen …";
    var xhr = new XMLHttpRequest();
    xhr.open("POST", form.action);
    xhr.setRequestHeader("X-Upload", "1");
    xhr.upload.addEventListener("progress", function (ev) {
      if (ev.lengthComputable) {
        var pct = Math.min(99, Math.floor(ev.loaded * 100 / ev.total));
        submit.textContent = "Wird hochgeladen … " + pct + " %";
      }
    });
    xhr.onload = function () {
      var next = "/konto#profilbild";
      try { next = JSON.parse(xhr.responseText).next || next; } catch (err) { /* z. B. 413 von nginx */ }
      if (xhr.status === 413) {
        busy = false;
        submit.textContent = label;
        setInfo("Die Datei ist zu groß für den Upload (höchstens 95 MB).", true);
        return;
      }
      var u = new URL(next, location.href);
      if (u.pathname === location.pathname) { location.hash = u.hash; location.reload(); }
      else location.href = u.href;
    };
    xhr.onerror = function () {
      busy = false;
      submit.textContent = label;
      setInfo("Der Upload ist abgebrochen. Prüfe die Verbindung und versuch es noch einmal.", true);
      submit.disabled = false;    // erneut versuchen erlaubt
    };
    xhr.send(new FormData(form));
  });

  // Läuft gerade eine Umwandlung: regelmäßig nachfragen und danach neu laden
  var job = document.querySelector("[data-avatar-job]");
  if (job) {
    var tries = 0;
    var poll = function () {
      fetch("/konto/profilbild/status", { credentials: "same-origin", cache: "no-store" })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (d.state !== "busy") location.reload();
          else if (++tries < 200) setTimeout(poll, 2500);
        })
        .catch(function () { if (++tries < 200) setTimeout(poll, 5000); });
    };
    setTimeout(poll, 2000);
  }
})();
