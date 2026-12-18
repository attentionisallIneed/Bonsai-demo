"""Disposable loopback fixtures. These are NOT GPU/model implementations."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

from aiohttp import ClientSession, web
from .candidate_v01 import BudgetEvidence
from .control_v01 import PRIMARY, SECONDARY, Refused


class MockCounter:
    fingerprint = "mock-template-tokenizer-v1-NOT-PRODUCTION"
    def __init__(self):
        self.tokens = 16
        self.instance = "fixture-secondary"
        self.calls = []

    async def __call__(self, body, path):
        self.calls.append((body, path))
        return BudgetEvidence(self.tokens, self.fingerprint, self.instance)


class MockModel:
    def __init__(self, name):
        self.name = name
        self.calls = []
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.break_stream = False
        self.hold = False

    async def handle(self, request):
        body = await request.json()
        self.calls.append({"request_id": request.headers.get("x-client-request-id"), "stream": body.get("stream", False)})
        self.started.set()
        rid = "mock-upstream-" + str(uuid.uuid4())
        if body.get("stream"):
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "X-Request-ID": rid})
            await response.prepare(request)
            await response.write(b'data: {"choices":[{"delta":{"content":"fixture"}}]}\n\n')
            if self.break_stream:
                request.transport.close()
                return response
            if self.hold:
                await self.finish.wait()
            await response.write(b"data: [DONE]\n\n")
            await response.write_eof()
            return response
        return web.json_response({"id": rid, "object": "chat.completion", "choices": [
            {"message": {"role": "assistant", "content": "MOCK ONLY"}, "finish_reason": "stop"}]},
            headers={"X-Request-ID": rid})

    def app(self):
        app = web.Application()
        app.router.add_post("/v1/chat/completions", self.handle)
        return app


class MockRuntime:
    simulation = True
    def __init__(self, root):
        self.root = Path(root)
        self.events = []
        self.proof = None
        self.release_ok = True
        self.load_ok = True
        self.video_gate = asyncio.Event()
        self.video_gate.set()
        self.video_runs = 0
        self.adapter = None

    async def prove_failover(self):
        if self.proof is None:
            raise Refused("FAILOVER_PROOF_MISSING")
        return await self.proof()

    async def release(self, mode):
        self.events.append(("release", mode))
        return {"idle": True, "released": self.release_ok, "vram_released": self.release_ok}

    async def load(self, mode):
        self.events.append(("load", mode))
        return {"mode": mode, "ready": self.load_ok, "inference_verified": self.load_ok}

    async def run_video(self, job):
        self.events.append(("video", job["job_id"]))
        self.video_runs += 1
        await self.video_gate.wait()
        # A real disposable CPU child process, never a GPU or production process.
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        process = await asyncio.create_subprocess_exec(sys.executable, "-I", "-c", "print('fixture work complete')",
                                                       stdout=asyncio.subprocess.PIPE, **options)
        output, _ = await process.communicate()
        if process.returncode != 0:
            raise Refused("MOCK_WORK_FAILED")
        if self.adapter:
            return await asyncio.to_thread(self.adapter.run, job)
        return {"artifact_ref": "fixture://" + job["job_id"], "receipt": "fixture-receipt"}


class H3FixtureReceipts:
    """Reuse the committed H3 FIFO and submission recovery with an in-memory server.
    All transport is injected; no default ComfyUI address is ever called.
    """
    def __init__(self, root):
        self.root = Path(root)
        self.history = {}
        self.posts = 0

    def transport(self, server, path, body=None):
        if server != "fixture://h3":
            raise RuntimeError("Only fixture transport permitted")
        if path == "/queue":
            return {"queue_running": [], "queue_pending": []}
        if path == "/prompt":
            self.posts += 1
            pid = body["prompt_id"]
            self.history[pid] = {
                "prompt": [0, pid, {}, body.get("extra_data", {})],
                "status": {"status_str": "success"}, "outputs": {}}
            return {"prompt_id": pid}
        if path.startswith("/history/"):
            pid = path[len("/history/"):]
            return {pid: self.history[pid]} if pid in self.history else {}
        if path.startswith("/history"):
            return self.history.copy()
        raise RuntimeError("Unknown fixture path")

    def run(self, job):
        from .vendor_h3.motion_workflow.submission import run_prompt
        folder = self.root / job["job_id"]
        folder.mkdir(parents=True, exist_ok=True)
        pid, _ = run_prompt({"fixture": {"class_type": "MockOnly"}}, folder, "fixture://h3", 2,
                            project_root=self.root, request=self.transport)
        return {"artifact_ref": "fixture://" + job["job_id"], "receipt": pid}
