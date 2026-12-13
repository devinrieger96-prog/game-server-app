// "Get the app" pop-up for phones and tablets. The same file is in the Music, Books, Cloud and Pantry apps.
// Android (Chrome, Edge, Samsung): the browser's own install prompt. Firefox on Android: where its menu item is.
// iPhone and iPad: Share, then Add to Home Screen. Never shown on computers, once the app is installed,
// inside another app's browser, or for 30 days after "Not now".
(function () {
  'use strict';
  var me = document.currentScript;
  var APP = (me && me.dataset.app) || document.title;
  var ICON = me && me.dataset.icon;
  var KEY = 'install-prompt', SNOOZE = 30 * 864e5, DELAY = 3500;
  var ua = navigator.userAgent;
  var ios = /iPhone|iPad|iPod/.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
  var android = /Android/.test(ua);
  var standalone = navigator.standalone === true ||
    ['standalone', 'fullscreen', 'minimal-ui'].some(function (m) { return matchMedia('(display-mode: ' + m + ')').matches; });

  function read() { try { return JSON.parse(localStorage.getItem(KEY)) || {}; } catch (e) { return {}; } }
  function save(v) { try { localStorage.setItem(KEY, JSON.stringify(v)); } catch (e) { /* private mode */ } }
  if (standalone) { save({ installed: Date.now() }); return; }
  if (!ios && !android) return;                                      // computers
  if (/FBAN|FBAV|Instagram|Line\/|Snapchat|; wv\)|GSA\//.test(ua)) return;  // in-app browsers can't install
  var st = read();
  if (st.installed || (st.snoozed && Date.now() - st.snoozed < SNOOZE)) return;

  var evt = null, sheet = null, wantNative = false;
  var chromium = android && !/Firefox\//.test(ua);
  window.addEventListener('beforeinstallprompt', function (e) {
    e.preventDefault(); evt = e;
    if (wantNative) { wantNative = false; schedule(); }
  });
  window.addEventListener('appinstalled', function () { save({ installed: Date.now() }); close(); });

  var SVG = {
    share: '<path d="M12 3v12M8 7l4-4 4 4"/><path d="M6 11H5a1 1 0 0 0-1 1v8a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-8a1 1 0 0 0-1-1h-1"/>',
    add: '<rect x="4" y="4" width="16" height="16" rx="4"/><path d="M12 8v8M8 12h8"/>',
    more: '<circle cx="5" cy="12" r="1.3"/><circle cx="12" cy="12" r="1.3"/><circle cx="19" cy="12" r="1.3"/>',
    kebab: '<circle cx="12" cy="5" r="1.3"/><circle cx="12" cy="12" r="1.3"/><circle cx="12" cy="19" r="1.3"/>',
    check: '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
    x: '<path d="M6 6l12 12M18 6L6 18"/>'
  };
  function ic(name) {
    return '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" ' +
      'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + SVG[name] + '</svg>';
  }
  function esc(s) { return String(s).replace(/[&<>"]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]; }); }

  function steps() {
    var v = +((ua.match(/Version\/(\d+)/) || [])[1] || 0);
    var otherIos = /CriOS|EdgiOS|FxiOS|OPiOS/.test(ua);
    if (ios && otherIos) return [
      ['share', 'Tap <b>Share</b> ' + ic('share') + ' in the address bar'],
      ['add', 'Choose <b>Add to Home Screen</b>'],
      ['check', 'Tap <b>Add</b>']];
    if (ios && v >= 26) return [
      ['more', 'Tap <b>More</b> ' + ic('more') + ' next to the address bar, then <b>Share</b> ' + ic('share')],
      ['add', 'Choose <b>Add to Home Screen</b> (tap <b>View More</b> if it isn’t there)'],
      ['check', 'Tap <b>Add</b>']];
    if (ios) return [
      ['share', 'Tap <b>Share</b> ' + ic('share') + ' in Safari’s toolbar'],
      ['add', 'Scroll down and choose <b>Add to Home Screen</b>'],
      ['check', 'Tap <b>Add</b>']];
    return [  // Firefox on Android
      ['kebab', 'Tap the <b>menu</b> ' + ic('kebab') + ' in the browser'],
      ['add', 'Choose <b>Add app to Home screen</b> or <b>Install</b>'],
      ['check', 'Tap <b>Add</b>']];
  }

  function busy() {  // another pop-up, tour or menu is open: wait for it
    return !!document.querySelector('dialog[open], .modal, [aria-modal="true"], details.menu[open], .sideopen') || document.hidden;
  }

  function open() {
    if (sheet) return;
    var native = !!evt;
    var body = native
      ? '<p class="ip-text">Open ' + esc(APP) + ' from your Home Screen like any other app. It starts faster, goes full screen and keeps working with no connection.</p>'
      : '<p class="ip-text">Add it to your Home Screen and ' + esc(APP) + ' opens full screen like any other app, starts faster and keeps working with no connection.</p>' +
        '<ol class="ip-steps">' + steps().map(function (s, i) {
          return '<li><span class="ip-n">' + (i + 1) + '</span><span>' + s[1] + '</span></li>';
        }).join('') + '</ol>';
    sheet = document.createElement('div');
    sheet.className = 'ip-wrap';
    sheet.innerHTML =
      '<div class="ip-sheet" role="dialog" aria-modal="true" aria-labelledby="ip-title">' +
        '<button type="button" class="ip-x" aria-label="Close">' + ic('x') + '</button>' +
        '<div class="ip-head">' +
          (ICON ? '<img class="ip-icon" src="' + esc(ICON) + '" alt="">' : '') +
          '<div><h2 id="ip-title">Get the ' + esc(APP) + ' app</h2><p class="ip-sub">Free, no app store needed</p></div>' +
        '</div>' + body +
        '<div class="ip-btns">' +
          '<button type="button" class="ip-later">Not now</button>' +
          (native ? '<button type="button" class="ip-go">Install</button>' : '<button type="button" class="ip-go">Got it</button>') +
        '</div>' +
      '</div>';
    document.body.appendChild(sheet);
    var go = sheet.querySelector('.ip-go');
    sheet.addEventListener('click', function (e) {
      if (e.target === sheet || e.target.closest('.ip-x, .ip-later')) { snooze(); close(); }
    });
    go.addEventListener('click', function () {
      if (!native) { snooze(); close(); return; }
      var e = evt; evt = null; close();
      if (!e) return;
      e.prompt();
      e.userChoice.then(function (c) { if (c.outcome === 'accepted') save({ installed: Date.now() }); else snooze(); })
        .catch(function () {});
    });
    document.addEventListener('keydown', onKey);
    requestAnimationFrame(function () { go.focus({ preventScroll: true }); });
  }
  function onKey(e) { if (e.key === 'Escape') { snooze(); close(); } }
  function snooze() { save({ snoozed: Date.now() }); }
  function close() {
    if (!sheet) return;
    var s = sheet; sheet = null;
    document.removeEventListener('keydown', onKey);
    s.classList.add('ip-out');
    setTimeout(function () { s.remove(); }, 260);
  }

  var tries = 0;
  function schedule() {
    setTimeout(function attempt() {
      if (busy() && ++tries < 20) { setTimeout(attempt, 4000); return; }
      if (!busy()) open();
    }, DELAY);
  }
  function start() {
    if (ios || !chromium) schedule();      // Safari and Firefox: show the steps
    else if (evt) schedule();              // Chrome already offered its prompt
    else wantNative = true;                // wait for Chrome; no offer means it's installed already
  }
  if (document.readyState === 'complete') start(); else window.addEventListener('load', start);
})();
