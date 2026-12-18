// Inlined by install.py inside the app's async bootstrap, before kit.start().
const { dn: paths } = await import("./__CHAT_MODULE__");
paths.SERVICE_WORKER = "/chat-worker";

// The native UI prompts even for a worker that's already activating. On existing
// installations finish the one-time handover before it starts watching updates.
const sw = navigator.serviceWorker;
if (sw?.controller && new URL(sw.controller.scriptURL).pathname !== paths.SERVICE_WORKER) {
    const migrate = async () => {
        const registration = await sw.register(paths.SERVICE_WORKER, { type: "module" });
        const worker = registration.installing || registration.waiting;
        if (!worker) return;
        await new Promise(resolve => {
            const check = () => {
                if (worker.state === "activated" || worker.state === "redundant") {
                    worker.removeEventListener("statechange", check);
                    resolve();
                }
            };
            worker.addEventListener("statechange", check);
            check();
        });
    };
    // A slow or unavailable service worker must never block login.
    await Promise.race([migrate(), new Promise(resolve => setTimeout(resolve, 3500))])
        .catch(() => { /* The native app will retry registration. */ });
}
