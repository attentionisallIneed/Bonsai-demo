"""Check mobile migration from the legacy Llama Chat worker without a key or model calls.

Run with .cache/chat-ui-test/Scripts/python.exe tests/qwen4_worker_browser.py
or add --url http://127.0.0.1:8081/ to test the deployed UI.
"""

import argparse
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


LEGACY = "/service-worker.js?legacy-test"
OLD_WORKER = """
self.addEventListener('install', event => event.waitUntil(self.skipWaiting()));
self.addEventListener('activate', event => event.waitUntil((async () => {
    const cache = await caches.open('llama-ui-legacy-test');
    await cache.put('/', new Response('stale chat shell'));
    await self.clients.claim();
})()));
self.addEventListener('fetch', event => {
    if (new URL(event.request.url).pathname === '/') {
        event.respondWith(caches.match('/'));
    }
});
"""

# Detect even a short-lived update dialog between calls to registration.update().
WATCH_UPDATES = """
window.updateDialogSeen = false;
new MutationObserver(() => {
    const text = document.body?.innerText || '';
    if (text.includes('A new version is available. Reload to update.') ||
        (text.includes('Update available') && text.includes('Reload'))) {
        window.updateDialogSeen = true;
    }
}).observe(document, {childList: true, subtree: true, characterData: true});
"""


def fixture(origin):
    def handle(route):
        request = route.request
        url = urlsplit(request.url)
        if (url.scheme, url.netloc) != (origin.scheme, origin.netloc) or request.method != "GET":
            return route.abort()
        if url.path == "/seed-worker":
            return route.fulfill(content_type="text/html", body="<p>Worker migration fixture</p>")
        if request.url.endswith(LEGACY):
            return route.fulfill(content_type="text/javascript", body=OLD_WORKER)
        if url.path in {"/props", "/models", "/v1/models", "/api/chat-skills"}:
            return route.fulfill(status=401, json={"error": {"code": 401, "message": "Access denied"}})
        if (url.path in {"/", "/skills", "/chat-worker", "/service-worker.js", "/config.json", "/build.json"}
                or url.path.startswith("/_app/")
                or request.resource_type in {"stylesheet", "image", "font", "manifest", "script"}):
            return route.continue_()
        return route.fulfill(status=404, json={})

    return handle


def assert_migrated(page):
    page.get_by_text("Enter API Key", exact=True).wait_for()
    page.wait_for_function("""() => {
        const current = navigator.serviceWorker.controller;
        return current?.state === 'activated' && new URL(current.scriptURL).pathname === '/chat-worker';
    }""")
    assert page.evaluate("""async () => {
        const reg = await navigator.serviceWorker.getRegistration('/');
        return reg?.active === navigator.serviceWorker.controller && !reg.waiting && !reg.installing;
    }"""), "Unexpected pending service worker"
    state = page.evaluate("""async () => ({
        caches: await caches.keys(),
        preserved: await (await caches.match('/fixture-value', {cacheName:'other-app-test'}))?.text(),
        local: localStorage.getItem('worker-fixture'),
        popup: window.updateDialogSeen
    })""")
    assert not any(name.startswith("llama-ui-") for name in state["caches"]), state
    assert state.get("preserved") == "keep this cache" and state["local"] == "keep this value", state
    assert state["popup"] is False, "Unexpected Reload prompt during worker migration"


def exercise(context, base):
    context.route("**/*", fixture(urlsplit(base)))
    page = context.new_page()
    page.set_default_timeout(12_000)
    page.add_init_script(WATCH_UPDATES)
    page.goto(base + "seed-worker")
    page.evaluate("""async script => {
        localStorage.setItem('worker-fixture', 'keep this value');
        const cache = await caches.open('other-app-test');
        await cache.put('/fixture-value', new Response('keep this cache'));
        await navigator.serviceWorker.register(script, {scope: '/'});
    }""", LEGACY)
    page.wait_for_function("path => navigator.serviceWorker.controller?.scriptURL.endsWith(path)", arg=LEGACY)
    assert page.evaluate("async () => (await fetch('/')).text()") == "stale chat shell"
    page.goto(base + "skills", wait_until="domcontentloaded")
    assert_migrated(page)

    for _ in range(3):
        page.evaluate("""async () => {
            const reg = await navigator.serviceWorker.getRegistration('/');
            await reg.update();
            window.dispatchEvent(new Event('focus'));
        }""")
        page.wait_for_load_state("networkidle")
        assert_migrated(page)
        page.reload(wait_until="domcontentloaded")
        assert_migrated(page)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:18087/")
    url = parser.parse_args().url
    origin = urlsplit(url)
    if (origin.scheme != "http" or origin.hostname not in {"localhost", "127.0.0.1", "::1"}
            or origin.path not in {"", "/"} or origin.username or origin.query or origin.fragment):
        parser.error("--url must be a local HTTP chat UI origin")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="msedge", headless=True, args=["--disable-gpu"])
        context = browser.new_context(**pw.devices["iPhone 13"], service_workers="allow")
        try:
            exercise(context, url.rstrip("/") + "/")
            print("Mobile worker migration, cache isolation and three update/reload cycles passed")
        finally:
            context.close()
            browser.close()


if __name__ == "__main__":
    main()
