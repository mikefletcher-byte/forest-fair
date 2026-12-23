// The generated page bundles its styles, UI script and icon sprite together.
const CACHE = "forest-fair-storefront-v8-stock1-yandexauth1";
const shell = [
    "./index.html", "./auth-client.js?v=yandex-auth-1", "./cart-client.js?v=yandex-link-1",
    "./manifest.json", "./icon-192.png", "./icon-512.png",
    "./assets/web-chat.css", "./assets/web-chat.js",
    "./assets/forest-canopy.webp", "./assets/forest-mist.webp", "./assets/forest-sunbeams.webp",
    "./assets/icons/telegram.svg", "./assets/icons/vk.svg", "./assets/icons/ok.svg",
    "./assets/icons/yandex.svg", "./assets/icons/avito.svg", "./assets/icons/forest.svg"
];
const staticURLs = new Set(shell.map(path => new URL(path, self.registration.scope).href));

self.addEventListener("install", event => {
    event.waitUntil(caches.open(CACHE).then(cache => cache.addAll(shell)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", event => {
    event.waitUntil((async () => {
        for (const name of await caches.keys()) {
            if (name.startsWith("forest-fair-storefront-") && name !== CACHE) await caches.delete(name);
        }
        await self.clients.claim();
    })());
});
self.addEventListener("fetch", event => {
    const request = event.request;
    const url = new URL(request.url);
    // Safari 15 must send API requests directly to avoid worker-induced CORS preflights.
    if (request.method !== "GET" || url.origin !== self.location.origin ||
        url.pathname.startsWith("/api/")) return;
    const home = request.mode === "navigate" &&
        [new URL("./", self.registration.scope).pathname, new URL("./index.html", self.registration.scope).pathname].includes(url.pathname);
    if (!home && !staticURLs.has(url.href)) return;
    event.respondWith((async () => {
        const cache = await caches.open(CACHE);
        const key = home ? "./index.html" : request;
        try {
            const response = await fetch(request);
            if (response.ok && (!home || !url.search)) {
                try { await cache.put(key, response.clone()); } catch (_) { /* A full disk should not block viewing. */ }
            }
            return response;
        } catch (error) {
            const saved = await cache.match(key);
            if (saved) return saved;
            throw error;
        }
    })());
});
