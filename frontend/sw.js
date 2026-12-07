/* Z Cust Man ERP shell cache (v3.4.16): instant repeat loads via stale-while-revalidate.
   API data (/api/*) is NEVER cached - always live from the network. */
const CACHE = 'zcm-shell-v2';

self.addEventListener('install', (event) => {
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)));
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET') return;
  if (url.origin !== self.location.origin) return; // CDN fonts/icons: let the browser load them normally (CSP-safe)
  if (url.pathname.startsWith('/api/')) return; // live data only
  event.respondWith((async () => {
    const cache = await caches.open(CACHE);
    const cached = await cache.match(event.request);
    const network = fetch(event.request).then((res) => {
      if (res && res.status === 200 && url.origin === self.location.origin) {
        cache.put(event.request, res.clone());
      }
      return res;
    }).catch(() => cached);
    return cached || network;
  })());
});
