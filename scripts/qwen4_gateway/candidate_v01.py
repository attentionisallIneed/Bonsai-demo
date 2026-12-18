"""Isolated candidate wiring. All upstreams must be disposable loopback fixtures."""
import asyncio
from dataclasses import dataclass
import json
import re
import secrets
from urllib.parse import urlparse
import uuid

from aiohttp import web
from .gateway import Gateway, NODES, PRIMARY, SECONDARY, AUTO, NO_STORE, POST_PATHS, headers, has_media, adapt_3060_effort
from .control_v01 import Refused

SAFE_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


@dataclass(frozen=True)
class Principal:
    name: str
    scopes: frozenset = frozenset({"control:read", "control:write", "video:read", "video:write"})
    # No cross-owner resource traversal scope exists in this candidate.


@dataclass(frozen=True)
class BudgetEvidence:
    prompt_tokens: int
    model_fingerprint: str
    node_instance_id: str
    scope: str = "rendered_full_request"
    max_context: int = 65536
    output_budget_includes_reasoning: bool = True


class CandidateGateway(Gateway):
    def __init__(self, backends, api_key, web_root, catalog_path, control, counter=None, fingerprint=None):
        # This safety boundary prevents candidate tests from reaching real nodes,
        # including the known local production endpoints.
        for node in backends.values():
            u = urlparse(node["url"])
            if u.scheme != "http" or u.hostname != "127.0.0.1" or not u.port or u.port in (8081, 8082, 8192, 18080, 18081):
                raise ValueError("Candidate upstreams must be disposable loopback fixtures")
        super().__init__(backends, api_key, web_root, catalog_path)
        self.control, self.counter, self.fingerprint = control, counter, fingerprint

    async def available(self):
        return [name for name in NODES if (await self.control.node_status(name))["accepting"]]

    async def budget(self, body, path, instance):
        if has_media(body):
            raise Refused("UNSUPPORTED_MEDIA", 422)
        limits = [body[k] for k in ("max_tokens", "max_completion_tokens", "max_output_tokens") if k in body]
        if not limits or any(type(n) is not int or n <= 0 for n in limits) or len(set(limits)) != 1:
            raise Refused("CONTEXT_BUDGET_UNVERIFIED", 422)
        # No heuristic fallback. A future production counter must pin the exact
        # template/tokenizer/thinking semantics of the deployed instance.
        if self.counter is None or not self.fingerprint:
            raise Refused("CONTEXT_BUDGET_UNVERIFIED", 422)
        evidence = await self.counter(body, path)
        if (not isinstance(evidence, BudgetEvidence) or evidence.scope != "rendered_full_request"
            or evidence.model_fingerprint != self.fingerprint or evidence.node_instance_id != instance
            or type(evidence.prompt_tokens) is not int or evidence.prompt_tokens < 0
            or type(evidence.max_context) is not int or evidence.max_context <= 0
            or evidence.output_budget_includes_reasoning is not True):
            raise Refused("CONTEXT_BUDGET_UNVERIFIED", 422)
        if evidence.prompt_tokens + limits[0] > min(65536, evidence.max_context):
            raise Refused("CONTEXT_BUDGET_EXCEEDED", 422)

    async def status(self, request):
        active = await self.available()
        if request.path == "/health":
            return web.json_response({"status": "ok" if active else "unavailable"},
                                     status=200 if active else 503, headers=NO_STORE)
        # Preserve the public response shape. No control state or identifiers.
        return web.json_response({"preferred": next(iter(active), None), "nodes": [
            {"id": n, "online": n in active, "decode_tps": self.speeds.get(n),
             "n_ctx": self.contexts.get(n), "vision": n == PRIMARY} for n in NODES]}, headers=NO_STORE)

    def denied(self, exc, rid):
        return web.json_response({"error": {"type": "gateway_error", "code": exc.status,
                                 "reason_code": exc.code, "message": str(exc)}},
                                 status=exc.status, headers={**NO_STORE, "X-Request-ID": rid})

    async def inference(self, request):
        rid = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        if not SAFE_ID.fullmatch(rid):
            return self.denied(Refused("INVALID_REQUEST_ID", 400), str(uuid.uuid4()))
        if not self.authenticated(request):
            return self.denied(Refused("UNAUTHORIZED", 401), rid)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise Refused("INVALID_BODY", 400)
            route = request.headers.get("X-Qwen-Route", body.get("model", AUTO))
            if not isinstance(route, str):
                raise Refused("UNKNOWN_MODEL", 404)
            route = self.aliases.get(route, route)
            if route not in (AUTO, *NODES):
                raise Refused("UNKNOWN_MODEL", 404)
            if route == SECONDARY and has_media(body):
                raise Refused("UNSUPPORTED_MEDIA", 422)
            selected = None
            reason = Refused("NO_AVAILABLE_NODE")
            for name in NODES:
                if route not in (AUTO, name) or (has_media(body) and name == SECONDARY):
                    continue
                state = await self.control.node_status(name)
                if not state["accepting"]:
                    reason = Refused("NODE_NOT_ACCEPTING" if state["ready"] else "DEPENDENCY_UNKNOWN")
                    continue
                payload = body.copy()
                payload["model"] = self.backends[name]["model"]
                if name == SECONDARY:
                    adapt_3060_effort(payload, request.path)
                    await self.budget(payload, request.path, state["node_instance_id"])
                try:
                    await self.control.reserve(name, rid, expected_instance=state["node_instance_id"])
                except Refused as exc:
                    if route == AUTO and exc.code in ("NODE_NOT_ACCEPTING", "DEPENDENCY_UNKNOWN", "STATE_CONFLICT"):
                        reason = exc
                        continue
                    raise
                selected = name
                break
            if selected is None:
                raise reason
        except Refused as exc:
            return self.denied(exc, rid)
        except (ValueError, RecursionError, TypeError):
            return self.denied(Refused("INVALID_BODY", 400), rid)
        definite = False
        successful = False
        upstream_id = None
        prepared = False
        try:
            outbound = headers(self.backends[selected], request)
            outbound["x-client-request-id"] = rid
            async with self.client.post(self.backends[selected]["url"] + request.path, json=payload,
                                        headers=outbound, allow_redirects=False) as upstream:
                upstream_id = upstream.headers.get("X-Request-ID")
                response = web.StreamResponse(status=upstream.status, headers={
                    **NO_STORE, "X-Request-ID": rid, "X-Qwen-Node": selected,
                    "X-Accel-Buffering": "no", "Content-Type": upstream.headers.get("Content-Type", "application/json")})
                await response.prepare(request)
                prepared = True
                async for chunk in upstream.content.iter_any():
                    await response.write(chunk)
                definite = True
                successful = 200 <= upstream.status < 300
                await response.write_eof()
                return response
        except asyncio.CancelledError:
            raise
        except Exception:
            # Even a failure before response headers may have reached the backend.
            # This isolated candidate never retries a dispatched request.
            if prepared:
                if request.transport:
                    request.transport.close()
                return response
            return self.denied(Refused("UPSTREAM_OUTCOME_UNKNOWN", 502), rid)
        finally:
            # Cancellation must not bypass durable uncertainty accounting.
            await asyncio.shield(self.control.finish(rid, definite, upstream_id, successful))

    async def page(self, request):
        if request.path == "/control" or request.path.startswith("/control/"):
            raise web.HTTPNotFound()
        return await super().page(request)


def public_app(gateway):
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


def control_app(control, token=None, *, principal=None, credentials=None):
    """Map server-held credentials to stable principals, never client assertions.
    Single-token compatibility requires an explicit principal. Credential rotation
    maps new sessions to the same Principal; tokens are never persisted as owners.
    """
    if credentials is not None:
        if token is not None or principal is not None:
            raise ValueError("Choose credentials mapping or token + principal")
        identities = dict(credentials)
    else:
        if not token or principal is None:
            raise ValueError("An explicit stable principal is required")
        identities = {token: principal}
    if not identities:
        raise ValueError("At least one authenticated principal is required")
    resolved = {}
    for secret, identity in identities.items():
        if not isinstance(secret, str) or not secret:
            raise ValueError("Invalid credential configuration")
        identity = Principal(identity) if isinstance(identity, str) else identity
        if not isinstance(identity, Principal):
            raise ValueError("Invalid principal configuration")
        control._principal(identity.name)
        resolved[secret] = identity

    principal_key = web.RequestKey("authenticated_principal", Principal)

    def require(request, scope):
        identity = request[principal_key]
        if scope not in identity.scopes:
            raise Refused("FORBIDDEN", 403)
        return identity.name

    @web.middleware
    async def authenticated(request, handler):
        # No query/header/body field supplied by the caller can set an owner.
        auth = request.headers.get("Authorization", "").encode()
        identity = None
        for secret, candidate in resolved.items():
            if secrets.compare_digest(auth, ("Bearer " + secret).encode()):
                identity = candidate
        if identity is None:
            return web.json_response({"error": {"type": "control_error", "code": "UNAUTHORIZED"}},
                                     status=401, headers=NO_STORE)
        request[principal_key] = identity
        try:
            return await handler(request)
        except Refused as exc:
            return web.json_response({"error": {"type": "control_error", "code": exc.code,
                                     "message": str(exc), "retryable": exc.status >= 500}},
                                     status=exc.status, headers=NO_STORE)
        except (ValueError, TypeError, KeyError):
            return web.json_response({"error": {"type": "control_error", "code": "INVALID_BODY"}}, status=400)

    async def get(request):
        kind = request.match_info.get("kind")
        if kind == "video-jobs":
            data = await control.video_status(request.match_info["id"], require(request, "video:read"))
        else:
            owner = require(request, "control:read")
            if "node" in request.match_info:
                data = await control.node_status(request.match_info["node"])
            elif kind == "transitions":
                data = await control.transition_status(request.match_info["id"], owner)
            else:
                data = await control.status(owner)
        return web.json_response(data, headers=NO_STORE)

    async def post(request):
        body = await request.json()
        if not isinstance(body, dict):
            raise Refused("INVALID_BODY", 400)
        key = request.headers.get("Idempotency-Key")
        if "node" in request.match_info:
            data = await control.admission(request.match_info["node"], body, key, require(request, "control:write"))
            code = 200
        elif request.match_info.get("id"):
            data = await control.video_cancel(request.match_info["id"], body, key, require(request, "video:write"))
            code = 200
        elif request.path.endswith("/transitions"):
            data = await control.transition(body, key, require(request, "control:write"))
            code = 202
        else:
            data = await control.video_submit(body, key, require(request, "video:write"))
            code = 202
        return web.json_response(data, status=code, headers=NO_STORE)

    app = web.Application(middlewares=[authenticated], client_max_size=1024 * 1024)
    app.router.add_get("/control/v1/status", get)
    app.router.add_get("/control/v1/nodes/{node}/status", get)
    app.router.add_post("/control/v1/nodes/{node}/admission", post)
    app.router.add_post("/control/v1/transitions", post)
    app.router.add_post("/control/v1/video-jobs", post)
    app.router.add_get("/control/v1/{kind:transitions|video-jobs}/{id}", get)
    app.router.add_post("/control/v1/video-jobs/{id}/cancel", post)
    return app
