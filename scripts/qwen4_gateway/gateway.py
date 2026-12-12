"""Same-origin Chat UI and model-aware reverse proxy for the two Qwen4 FRP links."""
import asyncio
import json
import math
import os
from pathlib import Path
import secrets
import time

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar, web


AUTO, PRIMARY, SECONDARY = "qwen4-auto", "qwen4-5070ti", "qwen4-3060"
NODES = (PRIMARY, SECONDARY)
QWEN_EFFORT = {"minimal": "low", "low": "low", "medium": "high", "high": "high",
               "xhigh": "xhigh", "max": "xhigh", "maximum": "xhigh"}
NO_STORE = {"Cache-Control": "private, no-store"}
POST_PATHS = (
    "/v1/chat/completions", "/v1/completions", "/v1/responses",
    "/v1/messages", "/v1/messages/count_tokens", "/completion",
    "/tokenize", "/detokenize", "/apply-template",
)
NETWORK_ERRORS = (ClientError, asyncio.TimeoutError)
PROBE_ERRORS = NETWORK_ERRORS + (KeyError, AttributeError, TypeError, ValueError)
UI = Path(__file__).with_name("ui")


def error(status, message):
    return web.json_response({"error": {"message": message, "code": status,
                                        "type": "gateway_error"}}, status=status, headers=NO_STORE)


def context_size(settings):
    # n_ctx_train is the training limit, not the window allocated at startup.
    value = settings.get("n_ctx") if isinstance(settings, dict) else None
    return value if type(value) is int and value > 0 else None


def adapt_3060_effort(payload, path):
    """Reconcile client effort with the Qwen template and the node's reasoning-off default."""
    kwargs = payload.get("chat_template_kwargs", {})
    if not isinstance(kwargs, dict):
        return
    thinking = payload.get("thinking")
    disabled = ((isinstance(thinking, dict) and thinking.get("type") == "disabled")
                or kwargs.get("enable_thinking") is False
                or payload.get("thinking_budget_tokens") == 0)
    # Rewrite only request options, never similarly named fields in messages or tool inputs.
    fields = [(None, "reasoning_effort"), ("chat_template_kwargs", "reasoning_effort")]
    if path in ("/v1/messages", "/v1/messages/count_tokens"):
        fields.append(("output_config", "effort"))
    if path in ("/v1/chat/completions", "/v1/responses"):
        fields.append(("reasoning", "effort"))
    found = False
    for section, field in fields:
        options = payload.get(section) if section else payload
        if not isinstance(options, dict) or not isinstance(options.get(field), str):
            continue
        effort = QWEN_EFFORT.get(options[field].lower())
        if not effort:
            continue
        found = True
        if section:
            options = payload[section] = options.copy()
        if disabled:
            options.pop(field)
        else:
            options[field] = effort
            if section == "reasoning" and path == "/v1/chat/completions":
                payload.setdefault("reasoning_effort", effort)
    if found:
        payload["chat_template_kwargs"] = {**payload.get("chat_template_kwargs", {}),
                                            "enable_thinking": not disabled}


def headers(node, request=None):
    result = {"Authorization": "Bearer " + node["key"], "Accept-Encoding": "identity"}
    if node.get("host"):
        result["Host"] = node["host"]
    if request is not None:
        for key in ("Accept", "anthropic-version", "anthropic-beta"):
            if key in request.headers:
                result[key] = request.headers[key]
    return result


def has_media(obj):
    if isinstance(obj, dict):
        if obj.get("type") in ("image", "image_url", "input_image", "video_url", "input_audio"):
            return True
        return any(has_media(x) for x in obj.values())
    return isinstance(obj, list) and any(has_media(x) for x in obj)


def last_speed(tail, streaming):
    # Read only a bounded suffix after forwarding it. Never retain prompts or responses.
    lines = reversed(tail.splitlines()) if streaming else (tail,)
    for line in lines:
        if streaming and not line.startswith(b"data:"):
            continue
        try:
            obj = json.loads(line[5:] if streaming else line)
            t = obj["timings"]
            value = t.get("predicted_per_second")
            if value is None:
                value = t["generated"] * 1000 / t["decode_ms"]
            if value > 0 and math.isfinite(value):
                return round(value, 2)
        except (KeyError, ValueError, TypeError, AttributeError, ArithmeticError, RecursionError):
            continue
    return None


class Gateway:
    def __init__(self, backends, api_key, web_root, catalog_path):
        if not api_key or not all(backends[n]["key"] for n in NODES):
            raise ValueError("Missing gateway or backend credential")
        self.backends = backends
        self.api_key = api_key.encode()
        self.aliases = {backends[PRIMARY]["model"]: AUTO, backends[SECONDARY]["model"]: SECONDARY}
        self.catalog = Path(catalog_path).read_bytes()
        json.loads(self.catalog)
        self.root = Path(web_root).resolve()
        entry = self.root / "skills-chat.html"
        html = (entry if entry.exists() else self.root / "index.html").read_text(encoding="utf-8")
        self.shell = html.replace("</head>", '<link rel="stylesheet" href="/gateway-ui/node-picker.css">'
                                  '<script src="/gateway-ui/node-picker.js"></script></head>', 1)
        self.online = {}
        self.contexts = {}
        self.speeds = {}
        self.lock = asyncio.Lock()
        self.checked = float("-inf")

    async def session(self, app):
        timeout = ClientTimeout(total=None, sock_connect=4, sock_read=600)
        async with ClientSession(timeout=timeout, cookie_jar=DummyCookieJar()) as self.client:
            yield

    async def probe(self, node):
        async def get(path):
            async with self.client.get(node["url"] + path, headers=headers(node),
                                       timeout=ClientTimeout(total=3), allow_redirects=False) as r:
                if r.status != 200:
                    return {}
                return await r.json()

        try:
            health, models = await asyncio.gather(get("/health"), get("/v1/models"))
            model = next((m for m in models["data"] if m.get("id") == node["model"]), None)
            if not model or health.get("status") != "ok" or not health.get("loaded", True):
                return False, None
        except PROBE_ERRORS:
            return False, None

        size = context_size(model.get("meta"))
        if size is None:
            try:
                props = await get("/props")
                size = context_size(props.get("default_generation_settings"))
            except PROBE_ERRORS:
                pass  # Optional metadata must not disable a healthy inference node.
        return True, size

    async def available(self):
        async with self.lock:
            if time.monotonic() - self.checked >= 3:
                states = await asyncio.gather(*(self.probe(self.backends[n]) for n in NODES))
                for name, (online, size) in zip(NODES, states):
                    self.online[name] = online
                    if online:
                        self.contexts[name] = size
                self.checked = time.monotonic()
        return [name for name in NODES if self.online[name]]

    async def status(self, request):
        active = await self.available()
        if request.path == "/health":
            return web.json_response({"status": "ok" if active else "unavailable"},
                                     status=200 if active else 503, headers=NO_STORE)
        return web.json_response({
            "preferred": next(iter(active), None),
            "nodes": [{"id": n, "online": n in active, "decode_tps": self.speeds.get(n),
                       "n_ctx": self.contexts.get(n), "vision": n == PRIMARY}
                      for n in NODES],
        }, headers=NO_STORE)

    def authenticated(self, request):
        scheme, _, key = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            key = request.headers.get("x-api-key", "")
        return secrets.compare_digest(key.encode(), self.api_key)

    async def metadata(self, request):
        if not self.authenticated(request):
            return error(401, "Invalid API key")
        if request.path == "/api/chat-skills":
            return web.Response(body=self.catalog, content_type="application/json", headers=NO_STORE)
        active = await self.available()
        default = next(iter(active), PRIMARY)
        # The single-model web client can pin a node without changing the model ID.
        if request.path in ("/props", "/models"):
            route = request.headers.get("X-Qwen-Route", AUTO)
            route = self.aliases.get(route, route)
            if route in NODES:
                default = route
            elif route != AUTO:
                return error(404, "Unknown inference route")
        if request.path == "/props":
            # Keep the chat client in single-model mode, even without any GPUs.
            return web.json_response({
                "model_path": AUTO, "model_alias": AUTO, "role": "model", "total_slots": 1,
                "default_generation_settings": {"n_ctx": self.contexts.get(default), "params": {}},
                "modalities": {"vision": default == PRIMARY, "video": False},
                "chat_template_caps": {"supports_tools": True},
                "is_sleeping": False,
            }, headers=NO_STORE)
        ids = (AUTO,) if request.path == "/models" else (AUTO, *NODES, *self.aliases)
        data = []
        for model in ids:
            route = self.aliases.get(model, model)
            target = default if route == AUTO else route
            data.append({"id": model, "object": "model", "created": 0, "owned_by": "qwen",
                         "meta": {"n_ctx": self.contexts.get(target)},
                         "architecture": {"input_modalities": ["text", "image"] if target == PRIMARY else ["text"]},
                         "status": {"value": "loaded" if target in active else "unloaded"}})
        return web.json_response({"object": "list", "data": data}, headers=NO_STORE)

    async def inference(self, request):
        if not self.authenticated(request):
            return error(401, "Invalid API key")
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError()
            media = has_media(body)
        except (ValueError, RecursionError):
            return error(400, "Expected a JSON object")
        name = request.headers.get("X-Qwen-Route", body.get("model", AUTO))
        if not isinstance(name, str):
            return error(400, "Invalid model")
        route = self.aliases.get(name, name)
        if route not in (AUTO, *NODES):
            return error(404, "Unknown model. Use qwen4-auto, qwen4-5070ti or qwen4-3060.")
        if media and route == SECONDARY:
            return error(400, "RTX 3060 accepts text only. Use qwen4-5070ti for images.")
        for name in await self.available():
            if route not in (AUTO, name) or (media and name == SECONDARY):
                continue
            node = self.backends[name]
            payload = body.copy()
            if request.path.startswith("/v1/") or "model" in payload:
                payload["model"] = node["model"]
            if name == SECONDARY:
                adapt_3060_effort(payload, request.path)
            try:
                upstream = await self.client.post(node["url"] + request.path, json=payload,
                                                  headers=headers(node, request), allow_redirects=False)
            except NETWORK_ERRORS:
                self.online[name] = False
                continue
            async with upstream:
                if upstream.status >= 500 or upstream.status in (401, 403):
                    self.online[name] = False
                    continue
                if 300 <= upstream.status < 400:
                    return error(502, "Unexpected backend redirect")
                # Once a response starts it must be delivered by this node alone.
                return await self.relay(request, name, upstream)
        if media:
            return error(503, "Image input requires the RTX 5070 Ti, which is unavailable.")
        return error(503, "No available inference node for " + route)

    async def relay(self, request, name, upstream):
        response = web.StreamResponse(status=upstream.status, headers={
            **NO_STORE, "X-Qwen-Node": name, "X-Accel-Buffering": "no",
            "Content-Type": upstream.headers.get("Content-Type", "application/json"),
        })
        await response.prepare(request)
        tail = bytearray()
        try:
            async for chunk in upstream.content.iter_any():
                await response.write(chunk)
                tail.extend(chunk)
                if len(tail) > 131072:
                    del tail[:-65536]
            await response.write_eof()
        except NETWORK_ERRORS:
            if request.transport:
                request.transport.close()
            return response
        rate = last_speed(tail, upstream.content_type == "text/event-stream")
        if rate:
            self.speeds[name] = rate
        return response

    async def page(self, request):
        path = request.path.lstrip("/")
        if path in ("gateway-ui/node-picker.js", "gateway-ui/node-picker.css"):
            return web.FileResponse(UI / path.split("/")[1], headers={"Cache-Control": "no-cache"})
        if path.startswith(("v1/", "api/", "gateway/", "gateway-ui/")):
            raise web.HTTPNotFound()
        if path in ("chat-worker", "service-worker.js"):
            path = "skills-worker.js"
        target = (self.root / path).resolve()
        if self.root not in target.parents and target != self.root:
            raise web.HTTPNotFound()
        if path in ("", "index.html", "skills", "skills-chat.html") or (
                not target.is_file() and "text/html" in request.headers.get("Accept", "")):
            return web.Response(text=self.shell, content_type="text/html", headers={"Cache-Control": "no-cache"})
        if not target.is_file():
            raise web.HTTPNotFound()
        cache = "public, max-age=31536000, immutable" if path.startswith("_app/immutable/") else "no-cache"
        if path in ("skills-worker.js", "_app/version.json", "build.json"):
            cache = "private, no-store"
        return web.FileResponse(target, headers={"Cache-Control": cache})


def create_app(backends, api_key, web_root, catalog_path):
    gateway = Gateway(backends, api_key, web_root, catalog_path)
    app = web.Application(client_max_size=32 * 1024 * 1024)
    app.cleanup_ctx.append(gateway.session)
    for path in ("/health", "/gateway/status"):
        app.router.add_get(path, gateway.status)
    for path in ("/props", "/models", "/v1/models", "/api/chat-skills"):
        app.router.add_get(path, gateway.metadata)
    for path in POST_PATHS:
        app.router.add_post(path, gateway.inference)
    app.router.add_get("/{path:.*}", gateway.page)
    return app


if __name__ == "__main__":
    private = Path(os.environ["CREDENTIALS_DIRECTORY"])
    config = json.loads((private / "config.json").read_bytes())
    app = create_app(config["backends"], config["api_key"], Path(__file__).with_name("web"),
                     private / "catalog.json")
    web.run_app(app, host=config["listen"], port=config["port"], access_log=None,
                handler_cancellation=True)
