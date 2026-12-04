self.addEventListener('install', (e) => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', (e) => {
    const url = new URL(e.request.url);
    // Let the browser send API requests directly. Safari 15 can add
    // Cache-Control to a CORS preflight when a worker forwards the request.
    if (e.request.method !== 'GET' || url.origin !== self.location.origin ||
        url.pathname.startsWith('/api/')) return;
    e.respondWith(fetch(e.request).catch(() => caches.match(e.request)));
});
