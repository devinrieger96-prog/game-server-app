// Games service worker. It only keeps the app's own look (styles, script, icons) and an
// offline notice on the phone. Pages, server status and the console always
// come from the server, because they can be private and change all the time.
var VERSION = '__VERSION__';
var CACHE = 'games-static-' + VERSION;
var PRECACHE = __PRECACHE__;
var OFFLINE = '/offline';

self.addEventListener('install', function (e) {
  e.waitUntil(caches.open(CACHE).then(function (c) { return c.addAll(PRECACHE); }).then(function () { return self.skipWaiting(); }));
});

self.addEventListener('activate', function (e) {
  // Drop caches from older versions (after a Force Update on Unraid).
  e.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (k) { return k.indexOf('games-static-') === 0 && k !== CACHE; })
      .map(function (k) { return caches.delete(k); }));
  }).then(function () { return self.clients.claim(); }));
});

self.addEventListener('fetch', function (e) {
  var req = e.request;
  if (req.method !== 'GET') return;
  var url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // Versioned static files: from the cache first, saved for next time.
  if (url.pathname.indexOf('/static/') === 0 && url.searchParams.get('v') === VERSION) {
    e.respondWith(caches.open(CACHE).then(function (c) {
      return c.match(req).then(function (hit) {
        return hit || fetch(req).then(function (res) { if (res.ok) c.put(req, res.clone()); return res; });
      });
    }));
    return;
  }

  // Page loads go to the server. Only if there's no connection at all, show the offline notice.
  if (req.mode === 'navigate' && OFFLINE) {
    e.respondWith(fetch(req).catch(function () {
      return caches.open(CACHE).then(function (c) { return c.match(OFFLINE); });
    }));
  }
  // Everything else (downloads, previews, uploads, share links): not touched.
});
