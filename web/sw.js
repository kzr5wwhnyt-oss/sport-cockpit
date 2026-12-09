// Netz zuerst, bei Offline der letzte Stand aus dem Cache.
const C = 'sc-v1';
self.addEventListener('install', e => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(clients.claim()));
self.addEventListener('fetch', e => {
  const u = new URL(e.request.url);
  if (e.request.method !== 'GET') return;
  const own = u.origin === location.origin;
  const lib = u.hostname === 'unpkg.com';
  if (!own && !lib) return;               // Kartenkacheln etc. normal laden
  const key = own ? u.origin + u.pathname : e.request.url;  // data.enc?t=… -> data.enc
  e.respondWith(fetch(e.request).then(r => {
    if (r.ok) { const cp = r.clone(); caches.open(C).then(c => c.put(key, cp)); }
    return r;
  }).catch(() => caches.open(C).then(c => c.match(key)).then(r => r || Response.error())));
});
