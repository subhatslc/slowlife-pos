const cacheName = 'slowlife-pos-v13';
const assets = ['./', './index.html', './style.css', './app.js', './store.js', './register.js', './scanner.js'];
const decoder = './node_modules/@zxing/library/umd/index.min.js';
self.addEventListener('install', event => event.waitUntil((async () => {
  const cache = await caches.open(cacheName);
  await cache.addAll(assets);
  // Keep core billing available even when setup omitted the optional scanner dependency.
  await cache.add(decoder).catch(() => {});
  await self.skipWaiting();
})()));
self.addEventListener('activate', event => event.waitUntil((async () => {
  for (const key of await caches.keys()) {
    if (key.startsWith('slowlife-pos-') && key !== cacheName) await caches.delete(key);
  }
  await self.clients.claim();
})()));
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  const known = [...assets, decoder].some(asset => new URL(asset, self.location).href === url.href);
  if (event.request.method === 'GET' && known) {
    event.respondWith(caches.open(cacheName).then(async cache => {
      const cached = await cache.match(event.request);
      if (cached) return cached;
      const response = await fetch(event.request);
      if (response.ok) await cache.put(event.request, response.clone());
      return response;
    }));
  }
});
