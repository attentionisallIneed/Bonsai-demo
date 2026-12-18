"""No ComfyUI import, GPU, external network or real process management."""
import asyncio
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase, mock, skipUnless

from scripts.mode_control import h3, h3_worker as worker


class FakeQueue:
    def __init__(self):
        self.mutex = threading.RLock()
        self.items = []

    def put(self, item):
        self.items.append(item)

    def get_tasks_remaining(self):
        return len(self.items)


class Barrier(IsolatedAsyncioTestCase):
    async def test_drain_includes_validation_then_queued_and_forbids_late_arrivals(self):
        queue = FakeQueue()
        gate = worker.Admission(queue)
        validating, release = asyncio.Event(), asyncio.Event()

        async def submit(_request):
            validating.set()
            await release.wait()
            queue.put("previously admitted")

        task = asyncio.create_task(gate.handle(SimpleNamespace(method="POST"), submit))
        await asyncio.wait_for(validating.wait(), 2)
        self.assertTrue(gate.apply("freeze"))
        self.assertFalse(gate.apply("stop"))
        with self.assertRaises(RuntimeError):
            queue.put("late")
        release.set()
        await task
        self.assertEqual(queue.items, ["previously admitted"])
        self.assertFalse(gate.apply("stop"))
        queue.items.clear()
        self.assertTrue(gate.apply("stop"))
        gate.apply("admit")
        self.assertFalse(gate.apply("stop"))

    @skipUnless(find_spec("aiohttp"), "use H3 Python for aiohttp fixture")
    async def test_aiohttp_paths_blocked_and_reopened(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        gate = worker.Admission(FakeQueue())

        @web.middleware
        async def middleware(request, handler):
            return await gate.handle(request, handler)

        async def ok(_request):
            return web.Response(text="ok")

        app = web.Application(middlewares=[middleware])
        app.router.add_route("*", "/{route:.*}", ok)
        async with TestClient(TestServer(app, host="127.0.0.1")) as client:
            gate.apply("freeze")
            for path in ("/prompt", "/api/prompt", "/future-submission-route"):
                self.assertEqual((await client.post(path)).status, 503)
            self.assertEqual((await client.get("/queue")).status, 200)
            gate.apply("admit")
            self.assertEqual((await client.post("/prompt")).status, 200)

    async def test_session_scoped_status_ack_and_clean_stop(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp)
            gate = worker.Admission(FakeQueue())
            command = state / "h3-command.json"
            status = state / "h3-status.json"
            old = dict(session="old", action="freeze", id="old", expires=time.time() + 5)
            h3.write_json(command, old)
            task = asyncio.create_task(worker.monitor(state, {"session": "new"}, gate))
            await asyncio.sleep(.05)
            self.assertTrue(h3.read_json(status)["accepting"])
            for action, ok in (("stop", False), ("freeze", True), ("stop", True)):
                key = str(time.monotonic_ns())
                h3.write_json(command, dict(old, session="new", id=key, action=action))
                for _ in range(100):
                    info = h3.read_json(status)
                    if info.get("ack") == key:
                        break
                    await asyncio.sleep(.02)
                self.assertEqual(info["ack"], key)
                self.assertEqual(info["ok"], ok)
            await asyncio.wait_for(task, 1)


class H3Adapter(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.h3 = h3.H3(self.path / "llm-server", self.path)

    def test_only_local_named_inputs_and_pinned_workflow(self):
        self.h3.validate(h3.PRESET, "demo")
        with self.assertRaises(ValueError):
            self.h3.validate("custom.json", "demo")
        for name in ("../escape", "demo.json", "item:alternate", "X" * 65, None):
            with self.assertRaises(ValueError):
                self.h3.validate(h3.PRESET, name)
        path = self.path / "h3-inputs" / "sample.json"
        path.parent.mkdir()
        h3.write_json(path, {"prompt": "near a river"})
        self.h3.validate(h3.PRESET, "sample")
        h3.write_json(path, {"prompt": "near a river", "workflow": "untrusted"})
        with self.assertRaises(ValueError):
            self.h3.validate(h3.PRESET, "sample")

    @mock.patch.object(h3, "_listeners")
    def test_unmanaged_listener_or_managed_plus_foreign_never_stopped(self, sockets):
        sockets.return_value = {(8191, 42, "127.0.0.1")}
        self.assertTrue(self.h3.observe()["present"])
        self.assertFalse(self.h3.observe()["managed"])
        with self.assertRaises(RuntimeError):
            self.h3.stop()
        h3.write_json(self.h3.status, dict(pid=43, ready=True, accepting=False,
                                           in_flight=0, session="test", updated=time.time()))
        sockets.return_value.add((8192, 43, "127.0.0.1"))
        with mock.patch.object(h3, "_owns_worker", return_value=True):
            with self.assertRaises(RuntimeError):
                self.h3.stop()
        self.assertFalse(self.h3.command.exists())

    def test_submit_transport_ignores_arbitrary_scheduler_destinations(self):
        with self.assertRaises(RuntimeError):
            worker.request("http://invalid", "/queue")
        with self.assertRaises(RuntimeError):
            worker.request(h3.SERVER, "/interrupt", {})

    def test_result_must_belong_to_the_job_and_be_a_real_mp4(self):
        output = self.path / "output/mode-control/run"
        output.mkdir(parents=True)
        clip = output / "clip.mp4"
        record = {"outputs": {"92": {"images": [dict(type="output", subfolder="mode-control/run",
                                                     filename=clip.name)]}}}
        with self.assertRaises(RuntimeError):
            worker.artifact(self.path, record, "92", "run")
        clip.write_bytes(b"fixture")
        with self.assertRaises(RuntimeError):
            worker.artifact(self.path, record, "92", "another-job")
        self.assertEqual(worker.artifact(self.path, record, "92", "run"), "mode-control/run/clip.mp4")
