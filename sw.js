const cacheName = 'slowlife-pos-v1';
const assets = ['./', './index.html', './style.css', './app.js', './store.js', './register.js'];
self.addEventListener('install', event => event.waitUntil(caches.open(cacheName).then(cache => cache.addAll(assets))));
self.addEventListener('activate', event => event.waitUntil((async () => {
  for (const key of await caches.keys()) {
    if (key.startsWith('slowlife-pos-') && key !== cacheName) await caches.delete(key);
  }
  await self.clients.claim();
})()));
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  const known = assets.some(asset => new URL(asset, self.location).href === url.href);
  if (event.request.method === 'GET' && known) {
    event.respondWith(caches.open(cacheName).then(async cache => (await cache.match(event.request)) ?? fetch(event.request)));
  }
});
