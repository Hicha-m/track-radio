// Only page loads go through here, and always to the network: rankings and live titles
// must stay fresh. Without a connection, a page of ours replaces the browser's error.
const CACHE = 'track-radio-__ASSET_VERSION__';
const OFFLINE = '/static/offline.html';
const SHELL = [OFFLINE, '/static/offline.css', '/static/logo.svg'];

self.addEventListener('install', event => {
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE);
    await cache.addAll(SHELL.map(url => new Request(url, {cache: 'reload'})));
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    for (const name of await caches.keys()) if (name.startsWith('track-radio-') && name !== CACHE) await caches.delete(name);
    // The request leaves while this worker starts, so it does not slow pages down.
    await self.registration.navigationPreload?.enable();
    await self.clients.claim();
  })());
});

async function page(event) {
  try {
    return await event.preloadResponse || await fetch(event.request);
  } catch (_) {
    return await caches.match(OFFLINE) || Response.error();
  }
}

self.addEventListener('fetch', event => {
  if (event.request.mode === 'navigate') event.respondWith(page(event));
  // The offline page's own style and logo, only when the network fails.
  else if (SHELL.includes(new URL(event.request.url).pathname) && !new URL(event.request.url).search) {
    event.respondWith(fetch(event.request).catch(async () => await caches.match(event.request) || Response.error()));
  }
});
