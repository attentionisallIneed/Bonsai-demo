"""Two loopback model servers exercise the gateway without a GPU or public credentials."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

try:
    from aiohttp import ClientPayloadError, ClientTimeout, web
    from aiohttp.test_utils import TestClient, TestServer
except ModuleNotFoundError as exc:
    if exc.name != "aiohttp":
        raise
    raise unittest.SkipTest("Install aiohttp to run the Qwen4 gateway tests") from exc

from scripts.qwen4_gateway.gateway import create_app, last_speed


AUTO = "qwen4-auto"
PRIMARY = "qwen4-5070ti"
BACKUP = "qwen4-3060"
CHAT = "/v1/chat/completions"
MESSAGES = "/v1/messages"
GATEWAY_KEY = "gateway-test-key"
AUTH = {"Authorization": f"Bearer {GATEWAY_KEY}"}
SKILLS = [{"name": "sample", "title": "Sample", "prompt": "Private test prompt"}]


class ModelServer:
    def __init__(self, name, model):
        self.name = name
        self.model = model
        self.key = f"test-key-for-{name}"
        self.online = True
        self.meta = {"n_ctx": 131072 if name == PRIMARY else 65536, "n_ctx_train": 1048576}
        self.props_ctx = self.meta["n_ctx"]
        self.chat_status = 200
        self.interrupt_stream = False
        self.finish_stream = asyncio.Event()
        self.requests = []
        self.received_keys = []
        app = web.Application()
        app.router.add_get("/health", self.handle)
        app.router.add_get("/v1/models", self.handle)
        app.router.add_get("/props", self.handle)
        app.router.add_post(CHAT, self.handle)
        app.router.add_post(MESSAGES, self.handle)
        app.router.add_post(MESSAGES + "/count_tokens", self.handle)
        self.server = TestServer(app)

    async def handle(self, request):
        auth = request.headers.get("Authorization")
        self.received_keys.append(auth)
        if not self.online:
            return web.json_response({"error": "unavailable"}, status=503)
        if request.path == "/health":
            return web.json_response({"status": "ok"})
        if auth != f"Bearer {self.key}":
            return web.json_response({"error": "invalid key"}, status=401)
        if request.path == "/v1/models":
            return web.json_response({"object": "list", "data": [{"id": self.model, "meta": self.meta}]})
        if request.path == "/props":
            return web.json_response({"default_generation_settings": {"n_ctx": self.props_ctx}})

        body = await request.json()
        self.requests.append(body)
        if self.chat_status != 200:
            return web.json_response({"error": "test failure"}, status=self.chat_status)
        if request.path == MESSAGES and body.get("stream"):
            return web.Response(content_type="text/event-stream",
                                body=b'event: message_stop\ndata: {"type":"message_stop"}\n\n')
        if not body.get("stream"):
            return web.json_response({"model": self.model, "choices": [
                {"message": {"role": "assistant", "content": self.name}, "finish_reason": "stop"}
            ]})

        stream = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await stream.prepare(request)
        chunk = {"model": self.model, "choices": [{"index": 0, "delta": {"content": self.name}}]}
        await stream.write(f"data: {json.dumps(chunk)}\n\n".encode())
        # Only release the tail after the client has read the first event.
        await self.finish_stream.wait()
        if self.interrupt_stream:
            request.transport.close()
        else:
            await stream.write(b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n')
            await stream.write(b"data: [DONE]\n\n")
        return stream


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.web_root = Path(folder.name) / "web"
        self.web_root.mkdir()
        (self.web_root / "index.html").write_text("<html><head></head><body>Chat</body></html>")
        self.catalog = Path(folder.name) / "catalog.json"
        self.catalog.write_text(json.dumps(SKILLS))
        self.primary = ModelServer(PRIMARY, "qwen4-35b-a3b")
        self.backup = ModelServer(BACKUP, "qwen4-35b-a3b-uncensored")
        self.backends = {}
        for node in (self.primary, self.backup):
            await node.server.start_server()
            self.addAsyncCleanup(node.server.close)
            self.backends[node.name] = {"url": str(node.server.make_url("/")).rstrip("/"),
                                        "key": node.key, "model": node.model}

    async def start_gateway(self):
        app = create_app(self.backends, GATEWAY_KEY, self.web_root, self.catalog)
        self.client = TestClient(TestServer(app), timeout=ClientTimeout(total=5))
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()

    async def chat(self, model=AUTO, stream=False, headers=AUTH):
        body = {"model": model, "messages": [{"role": "user", "content": "Hello"}], "stream": stream}
        return await self.client.post(CHAT, json=body, headers=headers)

    async def test_authentication_and_model_list(self):
        await self.start_gateway()
        for headers in ({}, {"Authorization": "Bearer wrong"}):
            for path in ("/v1/models", "/api/chat-skills"):
                self.assertEqual((await self.client.get(path, headers=headers)).status, 401)
            self.assertEqual((await self.chat(headers=headers)).status, 401)
        self.assertFalse(self.primary.requests or self.backup.requests)
        response = await self.client.get("/v1/models", headers=AUTH)
        self.assertEqual(response.status, 200)
        models = {m["id"] for m in (await response.json())["data"]}
        self.assertTrue({AUTO, PRIMARY, BACKUP}.issubset(models))

    async def test_automatic_manual_and_legacy_routes(self):
        await self.start_gateway()
        for model, node, headers in ((AUTO, self.primary, AUTH),
                                     (BACKUP, self.backup, AUTH),
                                     (self.primary.model, self.primary, AUTH),
                                     (self.primary.model, self.backup, {**AUTH, "X-Qwen-Route": BACKUP})):
            with self.subTest(model=model, node=node.name):
                response = await self.chat(model, headers=headers)
                self.assertEqual(response.status, 200)
                self.assertEqual(response.headers["X-Qwen-Node"], node.name)
                self.assertEqual((await response.json())["choices"][0]["message"]["content"], node.name)
                self.assertEqual(node.requests[-1]["model"], node.model)
        for node in (self.primary, self.backup):
            self.assertEqual(len(node.requests), 2)
            self.assertNotIn(AUTH["Authorization"], node.received_keys)
            self.assertIn(f"Bearer {node.key}", node.received_keys)

    async def test_offline_primary(self):
        self.primary.online = False
        await self.start_gateway()
        self.assertEqual((await self.client.get("/health")).status, 200)
        response = await self.client.get("/gateway/status")
        info = await response.json()
        self.assertEqual(info["preferred"], BACKUP)
        self.assertEqual({n["id"]: n["online"] for n in info["nodes"]}, {PRIMARY: False, BACKUP: True})
        for node in (self.primary, self.backup):
            self.assertNotIn(node.key, json.dumps(info))
        self.assertEqual((await self.chat()).headers["X-Qwen-Node"], BACKUP)
        self.assertEqual((await self.chat(PRIMARY)).status, 503)
        self.assertEqual(len(self.backup.requests), 1)

    async def test_runtime_context_and_browser_selection(self):
        self.backup.props_ctx = 8192  # Model metadata takes priority when present.
        await self.start_gateway()
        status = await (await self.client.get("/gateway/status")).json()
        self.assertEqual({n["id"]: (n["n_ctx"], n["vision"]) for n in status["nodes"]},
                         {PRIMARY: (131072, True), BACKUP: (65536, False)})
        for route, expected in ((BACKUP, 65536), (PRIMARY, 131072), (AUTO, 131072)):
            with self.subTest(route=route):
                headers = {**AUTH, "X-Qwen-Route": route}
                props = await (await self.client.get("/props", headers=headers)).json()
                self.assertEqual(props["default_generation_settings"]["n_ctx"], expected)
                self.assertEqual(props["modalities"]["vision"], route != BACKUP)
                models = await (await self.client.get("/models", headers=headers)).json()
                self.assertEqual(models["data"][0]["meta"]["n_ctx"], expected)
        models = await (await self.client.get("/v1/models", headers=AUTH)).json()
        contexts = {m["id"]: m["meta"]["n_ctx"] for m in models["data"]}
        self.assertEqual(contexts[BACKUP], 65536)
        self.assertEqual(contexts[self.backup.model], 65536)

    async def test_context_tracks_failover_reconfiguration_and_recovery(self):
        await self.start_gateway()
        # Advance only the gateway's cache clock, leaving the asyncio loop clock alone.
        with patch("scripts.qwen4_gateway.gateway.time") as clock:
            clock.monotonic.return_value = 0

            async def check_auto(node, expected):
                clock.monotonic.return_value += 10
                props = await (await self.client.get("/props", headers=AUTH)).json()
                self.assertEqual(props["default_generation_settings"]["n_ctx"], expected)
                self.assertEqual((await self.chat()).headers["X-Qwen-Node"], node)

            await check_auto(PRIMARY, 131072)
            self.primary.online = False
            await check_auto(BACKUP, 65536)
            # The reconfigured engine exposes only n_ctx_train in /v1/models.
            del self.backup.meta["n_ctx"]
            self.backup.props_ctx = 32768
            await check_auto(BACKUP, 32768)
            self.primary.online = True
            await check_auto(PRIMARY, 131072)

    async def test_unknown_context_keeps_healthy_node_available(self):
        self.primary.online = False
        del self.backup.meta["n_ctx"]
        self.backup.props_ctx = None
        await self.start_gateway()
        status = await (await self.client.get("/gateway/status")).json()
        self.assertEqual(status["preferred"], BACKUP)
        self.assertIsNone(next(n["n_ctx"] for n in status["nodes"] if n["id"] == BACKUP))
        self.assertEqual((await self.chat()).headers["X-Qwen-Node"], BACKUP)

    async def test_both_offline_web_and_skills_still_available(self):
        self.primary.online = self.backup.online = False
        await self.start_gateway()
        self.assertEqual((await self.client.get("/health")).status, 503)
        self.assertEqual((await self.chat()).status, 503)
        self.assertIn("Chat", await (await self.client.get("/")).text())
        catalog = await self.client.get("/api/chat-skills", headers=AUTH)
        self.assertEqual(await catalog.json(), SKILLS)

    async def test_unavailable_before_generation_switches_only_in_auto(self):
        self.primary.chat_status = 503
        await self.start_gateway()
        self.assertEqual((await self.chat()).headers["X-Qwen-Node"], BACKUP)
        self.assertEqual(len(self.primary.requests), 1)
        self.assertEqual((await self.chat(PRIMARY)).status, 503)
        self.assertEqual(len(self.backup.requests), 1)

    async def test_claude_effort_adapted_only_on_3060_after_failover(self):
        self.primary.chat_status = 503
        await self.start_gateway()
        tool_input = {"reasoning_effort": "max", "output_config": {"effort": "max"}}
        output_format = {"type": "json_schema", "schema": {"type": "object"}}
        body = {
            "model": AUTO, "stream": True, "max_tokens": 512,
            "output_config": {"effort": "max", "format": output_format},
            "tools": [{"name": "lookup", "input_schema": {"type": "object"}}],
            "messages": [
                {"role": "user", "content": "Use max"},
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "t1", "name": "lookup", "input": tool_input}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
            ],
        }
        headers = {"x-api-key": GATEWAY_KEY, "anthropic-version": "2023-06-01"}
        response = await self.client.post(MESSAGES, headers=headers, json=body)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["X-Qwen-Node"], BACKUP)
        self.assertIn(b"event: message_stop", await response.read())
        self.assertEqual(self.primary.requests, [{**body, "model": self.primary.model}])
        self.assertEqual(self.backup.requests, [{
            **body, "model": self.backup.model, "output_config": {"effort": "xhigh", "format": output_format},
            "chat_template_kwargs": {"enable_thinking": True},
        }])

    async def test_openai_effort_with_offline_primary_and_pinned_3060(self):
        self.primary.online = False
        await self.start_gateway()
        for route, effort, expected in ((self.primary.model, "max", "xhigh"), (BACKUP, "max", "xhigh"),
                                        (AUTO, "medium", "high"), (AUTO, "minimal", "low"),
                                        (BACKUP, "low", "low"), (AUTO, "high", "high")):
            with self.subTest(route=route, effort=effort):
                body = {"model": route, "reasoning_effort": effort,
                        "messages": [{"role": "user", "content": "max"}]}
                response = await self.client.post(CHAT, headers=AUTH, json=body)
                self.assertEqual(response.status, 200)
                self.assertEqual(self.backup.requests[-1], {**body, "model": self.backup.model,
                                                            "reasoning_effort": expected,
                                                            "chat_template_kwargs": {"enable_thinking": True}})
        self.assertFalse(self.primary.requests)

    async def test_count_tokens_and_explicit_thinking_opt_out(self):
        await self.start_gateway()
        for disabled in (False, True):
            body = {"model": BACKUP, "messages": [{"role": "user", "content": "hi"}],
                    "output_config": {"effort": "max", "other": 42},
                    "thinking": {"type": "disabled" if disabled else "adaptive"}}
            r = await self.client.post(MESSAGES + "/count_tokens", headers=AUTH, json=body)
            self.assertEqual(r.status, 200)
            sent = self.backup.requests[-1]
            self.assertEqual(sent["chat_template_kwargs"]["enable_thinking"], not disabled)
            self.assertEqual(sent["output_config"], {"other": 42} if disabled else
                             {"other": 42, "effort": "xhigh"})

    async def test_nested_and_default_effort(self):
        await self.start_gateway()
        for options, expected in (
            ({}, {}),
            ({"reasoning_effort": "none"}, {"reasoning_effort": "none"}),
            ({"reasoning": {"effort": "max"}}, {"reasoning": {"effort": "xhigh"},
                "reasoning_effort": "xhigh", "chat_template_kwargs": {"enable_thinking": True}}),
            ({"chat_template_kwargs": {"reasoning_effort": "medium", "extra": 1}},
             {"chat_template_kwargs": {"reasoning_effort": "high", "extra": 1, "enable_thinking": True}}),
            ({"reasoning_effort": "max", "chat_template_kwargs": {"enable_thinking": False}},
             {"chat_template_kwargs": {"enable_thinking": False}}),
        ):
            body = {"model": BACKUP, "messages": [{"role": "user", "content": "hi"}]}
            r = await self.client.post(CHAT, headers=AUTH, json={**body, **options})
            self.assertEqual(r.status, 200)
            self.assertEqual(self.backup.requests[-1], {**body, "model": self.backup.model, **expected})

    async def test_bad_request_is_not_retried(self):
        self.primary.chat_status = 400
        await self.start_gateway()
        self.assertEqual((await self.chat()).status, 400)
        self.assertFalse(self.backup.requests)

    async def test_image_input_is_not_sent_to_text_only_node(self):
        self.primary.online = False
        await self.start_gateway()
        body = {"messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}]}
        for route, status in ((AUTO, 503), (BACKUP, 400)):
            response = await self.client.post(CHAT, headers=AUTH, json={**body, "model": route})
            self.assertEqual(response.status, status)
        self.assertFalse(self.backup.requests)

    async def test_browser_login_and_private_paths(self):
        await self.start_gateway()
        self.assertEqual((await self.client.get("/props")).status, 401)
        props = await (await self.client.get("/props", headers=AUTH)).json()
        self.assertEqual(props["model_alias"], AUTO)
        models = await (await self.client.get("/models", headers=AUTH)).json()
        self.assertEqual([item["id"] for item in models["data"]], [AUTO])
        self.assertIn("/gateway-ui/node-picker.js", await (await self.client.get("/")).text())
        for path in ("/catalog.json", "/..%2Fcatalog.json", "/gateway-ui/..%2Fgateway.py",
                     "/api/chat-skills/", "/v1/slots"):
            self.assertEqual((await self.client.get(path)).status, 404)
        self.assertEqual((await self.chat("unknown")).status, 404)
        self.assertFalse(self.backup.requests or self.primary.requests)

    def test_timings_from_both_engines(self):
        body = b'{"timings":{"generated":10,"decode_ms":250}}'
        self.assertEqual(last_speed(body, False), 40)
        stream = b'data: {"timings":{"predicted_per_second":50.123}}\n\ndata: [DONE]\n\n'
        self.assertEqual(last_speed(stream, True), 50.12)
        self.assertIsNone(last_speed(b'data: [DONE]', True))

    async def read_first_event(self):
        await self.start_gateway()
        try:
            response = await self.chat(stream=True)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.content_type, "text/event-stream")
            initial = await response.content.readuntil(b"\n\n")
            self.assertIn(PRIMARY.encode(), initial)
            return response
        finally:
            self.primary.finish_stream.set()
            self.backup.finish_stream.set()

    async def test_first_event_arrives_before_done(self):
        response = await self.read_first_event()
        self.assertIn(b"data: [DONE]", await response.read())

    async def test_interrupted_stream_never_replays_on_backup(self):
        self.primary.interrupt_stream = True
        response = await self.read_first_event()
        try:
            tail = await response.read()
        except ClientPayloadError:
            pass  # The gateway closed the partial chunked response.
        else:
            self.assertNotIn(BACKUP.encode(), tail)
        self.assertFalse(self.backup.requests)
