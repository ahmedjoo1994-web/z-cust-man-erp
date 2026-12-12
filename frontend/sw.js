/* Z Cust Man ERP v3.4.79 shell cache: HTML navigations are network-first
   so a new UI build appears immediately instead of a stale cached shell;
   static assets use stale-while-revalidate. API data (/api/*) is NEVER
   cached - always live from the network. Bump CACHE with every build. */
const CACHE = 'zcm-shell-v65';
const SW_VERSION = 'v65';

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

self.addEventListener('message', (event) => {
  if (event.data && event.data.type === 'CHECK_SW_UPDATE') {
    event.ports[0].postMessage({ swVersion: SW_VERSION, cache: CACHE });
  }
});

self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET') return;
  if (url.origin !== self.location.origin) return; // CDN fonts/icons: let the browser load them normally (CSP-safe)
  if (url.pathname.startsWith('/api/')) return; // live data only
  event.respondWith((async () => {
    const cache = await caches.open(CACHE);
    const isNavigate = event.request.mode === 'navigate'
      || (event.request.headers.get('accept') || '').includes('text/html');
    if (isNavigate) {
      try {
        const res = await fetch(event.request);
        if (res && res.status === 200) {
          // Guarded: some browsers reject cache.put() for navigate-mode
          // requests; a failed put must never fall back to the stale shell.
          try { await cache.put(url.href, res.clone()); } catch (_) {}
        }
        return res;
      } catch (e) {
        const cachedNav = await cache.match(event.request);
        if (cachedNav) return cachedNav;
        throw e;
      }
    }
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

