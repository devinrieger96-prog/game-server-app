// Games: small helpers for the pages. No framework.
document.addEventListener('DOMContentLoaded', function () {
  var csrf = (document.querySelector('meta[name=csrf]') || {}).content || '';

  // Busy state and "are you sure" on forms.
  document.querySelectorAll('form[data-confirm]').forEach(function (f) {
    f.addEventListener('submit', function (e) { if (!window.confirm(f.dataset.confirm)) { e.preventDefault(); e.stopImmediatePropagation(); } });
  });
  document.querySelectorAll('form[data-busy]').forEach(function (f) {
    f.addEventListener('submit', function () {
      var b = f.querySelector('button:not([type=button])');
      if (b) { setTimeout(function () { b.disabled = true; b.textContent = f.dataset.busy; }, 0); }
    });
  });

  // Copy buttons (the server address).
  document.addEventListener('click', function (e) {
    var b = e.target.closest('[data-copy]');
    if (!b) return;
    var text = b.dataset.copy;
    var done = function () { b.classList.add('copied'); b.title = 'Copied'; setTimeout(function () { b.classList.remove('copied'); b.title = 'Copy the address'; }, 1600); };
    if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(done, function () {});
    else { var t = document.createElement('textarea'); t.value = text; document.body.appendChild(t); t.select(); try { document.execCommand('copy'); done(); } catch (x) {} t.remove(); }
  });

  // Server cards keep themselves up to date (status, who's on).
  var box = document.querySelector('[data-refresh]');
  if (box) {
    var refresh = function () {
      if (document.visibilityState !== 'visible') return;
      fetch(box.dataset.refresh, { credentials: 'same-origin' }).then(function (r) { return r.ok ? r.text() : null; })
        .then(function (html) { if (html !== null && !box.querySelector('form button:disabled')) box.innerHTML = html; }).catch(function () {});
    };
    setInterval(refresh, 8000);
    document.addEventListener('visibilitychange', refresh);
  }

  // A server's page: reload while it's starting or busy, so the status follows along.
  var live = document.querySelector('[data-refresh-status]');
  if (live && /^(starting|busy)$/.test(live.dataset.refreshStatus)) setTimeout(function () { location.reload(); }, 6000);

  // Console: the server's log, and commands.
  var log = document.querySelector('[data-log]');
  if (log) {
    var loadLog = function () {
      fetch(log.dataset.log, { credentials: 'same-origin' }).then(function (r) { return r.json(); }).then(function (j) {
        var atEnd = log.scrollTop + log.clientHeight >= log.scrollHeight - 30;
        log.textContent = j.log || '(Nothing in the log yet.)';
        if (atEnd) log.scrollTop = log.scrollHeight;
      }).catch(function () {});
    };
    loadLog();
    setInterval(function () { if (document.visibilityState === 'visible') loadLog(); }, 5000);
    var rl = document.querySelector('[data-log-reload]');
    if (rl) rl.addEventListener('click', loadLog);
    var cf = document.querySelector('[data-command]'), out = document.querySelector('[data-command-out]');
    if (cf) cf.addEventListener('submit', function (e) {
      e.preventDefault();
      var data = new FormData(cf); data.set('csrf', csrf);
      fetch(cf.dataset.command, { method: 'POST', body: data, headers: { Accept: 'application/json' }, credentials: 'same-origin' })
        .then(function (r) { return r.json(); })
        .then(function (j) { out.textContent = j.error || j.output; out.classList.toggle('errtext', !!j.error); if (!j.error) { cf.reset(); setTimeout(loadLog, 800); } })
        .catch(function () { out.textContent = "Couldn't reach the app."; });
    });
  }

  // New server form: show the version box or the modpack box to match the type.
  var form = document.querySelector('.srvform');
  if (form) {
    var sync = function () {
      var k = (form.querySelector('input[name=kind]:checked') || {}).value || 'PAPER';
      var pack = k === 'MODRINTH' || k === 'CURSEFORGE';
      form.querySelectorAll('[data-show=plain]').forEach(function (el) { el.hidden = pack; });
      form.querySelectorAll('[data-show=pack]').forEach(function (el) { el.hidden = !pack; });
      var mp = form.querySelector('input[name=modpack]');
      if (mp) mp.placeholder = k === 'CURSEFORGE' ? 'https://www.curseforge.com/minecraft/modpacks/…' : 'https://modrinth.com/modpack/…';
    };
    form.addEventListener('change', sync); sync();
  }

  // Players: the Minecraft name box saves when you leave it.
  document.querySelectorAll('.mcform input[name=mc_name]').forEach(function (i) {
    var was = i.value;
    i.addEventListener('change', function () { if (i.value !== was) i.form.submit(); });
  });

  if ('serviceWorker' in navigator && window.isSecureContext) {
    registerSW('/sw.js', { scope: '/' }).catch(function () {});
  }
});

// Settings: app colour swatches change the colour straight away and save it in the background.
document.addEventListener('click', function (e) {
  var b = e.target.closest('[data-swatches] .swatch');
  if (!b) return;
  e.preventDefault();
  var form = b.closest('form');
  document.documentElement.dataset.theme = b.value;
  form.querySelectorAll('.swatch').forEach(function (x) { var on = x === b; x.classList.toggle('on', on); x.setAttribute('aria-checked', on ? 'true' : 'false'); });
  var data = new FormData(form); data.set('color', b.value);
  fetch(form.action, { method: 'POST', body: data, headers: { Accept: 'application/json' }, credentials: 'same-origin' })
    .then(function (r) { return r.json(); })
    .then(function (j) { var f = document.getElementById('favicon'); if (f && j.icon) f.href = j.icon; if (j.icon) document.querySelectorAll('img.themelogo').forEach(function (i) { i.src = j.icon; }); iosIconTip(form); })
    .catch(function () {});
});

// Service worker with forced updates: check for a new version whenever the app is opened or brought back
// to the front, and once a new version takes over, reload the page so it runs the new files (not while
// something is playing: then it waits until the app is next brought back).
function registerSW(url, opts) {
  var had = !!navigator.serviceWorker.controller, pending = false;
  function playing() { return [].some.call(document.querySelectorAll("audio,video"), function (m) { return !m.paused; }); }
  function tryReload() {
    if (pending && document.visibilityState === "visible" && !playing()) { pending = false; location.reload(); }
  }
  navigator.serviceWorker.addEventListener("controllerchange", function () { if (had) { pending = true; tryReload(); } had = true; });
  document.addEventListener("visibilitychange", tryReload);
  return navigator.serviceWorker.register(url, Object.assign({ updateViaCache: "none" }, opts || {})).then(function (reg) {
    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState === "visible") reg.update().catch(function () {});
    });
    return reg;
  });
}

// On an iPhone or iPad, an app added to the Home Screen keeps the icon it was added with: iOS never
// updates it. After a colour change there, say how to get the icon in the new colour.
function iosIconTip(after) {
  if (navigator.standalone !== true || !after || document.querySelector(".iostip")) return;
  var p = document.createElement("p");
  p.className = "muted iostip";
  p.style.marginTop = "10px";
  p.textContent = "On iPhone the Home Screen icon keeps its old colour. To get the new one, press and hold the app " +
    "on your Home Screen, choose Remove App, then open this site in Safari and pick Share, then Add to Home Screen.";
  after.insertAdjacentElement("afterend", p);
}
