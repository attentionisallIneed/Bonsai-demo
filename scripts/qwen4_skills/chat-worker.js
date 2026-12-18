// The UI's hashed assets use the browser's HTTP cache. Leave the live shell,
// release metadata and authenticated requests on the network.
self.addEventListener('install', event => {
    event.waitUntil(self.skipWaiting());
});

self.addEventListener('activate', event => {
    event.waitUntil((async () => {
        const old = (await caches.keys()).filter(name => name.startsWith('llama-ui-'));
        await Promise.all(old.map(name => caches.delete(name)));
        await self.clients.claim();
    })());
});
