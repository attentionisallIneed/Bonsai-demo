"""Imagen mode tests with fake workers and a temporary IPC directory only."""
import asyncio
from contextlib import nullcontext
from importlib.util import find_spec
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
from unittest import TestCase, IsolatedAsyncioTestCase, mock, skipUnless

from scripts.mode_control import h3, h3_worker, image, image_worker


class ImageAdapter(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.service = image.Image(self.root / "llm-server", self.root)
        self.service.runtime.mkdir(parents=True)

    def test_preflight_checks_thermal_extension_and_model_files(self):
        s = self.service
        for path in [s.python, s.runtime / "ComfyUI/main.py", s.project / "inference/h3_nodes.yaml",
                     *(s.project / "inference/comfy_nodes/imagen_h3_cooling" / name
                       for name in ("__init__.py", "cooling.py", "windows.py")),
                     *(s.runtime / "models" / model for model in image.MODELS)]:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fixture")
        settings = s.project / "inference/comfy_nodes/imagen_h3_cooling/settings.json"
        with self.assertRaises(RuntimeError):
            s.preflight()
        h3.write_json(settings, {"enabled": True})
        s.preflight()
        (s.runtime / "models" / image.MODELS[0]).write_bytes(b"")
        with self.assertRaises(RuntimeError):
            s.preflight()

    @mock.patch.object(image, "control_lock", return_value=nullcontext())
    @mock.patch.object(image, "_queue_available", return_value=True)
    @mock.patch.object(image, "_listeners", return_value=set())
    @mock.patch.object(image.subprocess, "Popen")
    def test_launch_contract_and_conflict_check(self, spawn, ports, queue, lock):
        s = self.service
        spawn.return_value.poll.return_value = None
        with mock.patch.object(s, "preflight"), mock.patch.object(s, "observe",
                side_effect=[{"present": False}, {"present": False}, {"accepting": True}]), \
                mock.patch.object(image.subprocess, "CREATE_NO_WINDOW", 1, create=True):
            ports.return_value = {(8082, 123, "127.0.0.1")}
            with self.assertRaises(RuntimeError):
                s.start()
            spawn.assert_not_called()
            ports.return_value = set()
            s.start()
        args = spawn.call_args.args[0]
        self.assertEqual(args[0], s.python)
        self.assertIn(str(s.runtime / "ComfyUI/main.py"), args)
        self.assertEqual(args[args.index("--base-directory") + 1], str(s.runtime))
        self.assertEqual(args[args.index("--listen") + 1], "127.0.0.1")
        self.assertEqual(args[args.index("--port") + 1], "8189")
        self.assertIn("--disable-all-custom-nodes", args)
        self.assertIn("--disable-api-nodes", args)
        self.assertEqual(args[args.index("--whitelist-custom-nodes") + 1], "imagen_h3_cooling")
        self.assertNotIn("BONSAI_API_KEY", spawn.call_args.kwargs["env"])
        queue.assert_called_once()
        lock.assert_called_with(s.runtime)

    @mock.patch.object(image, "_listeners", return_value={(8189, 123, "127.0.0.1")})
    @mock.patch.object(image.psutil, "Process")
    def test_identity_staleness_and_foreign_listener(self, process, ports):
        s = self.service
        process.return_value.create_time.return_value = 1
        process.return_value.cmdline.return_value = [str(s.python), *s.argv]
        status = dict(pid=123, born=1, session="fixture", ready=True,
                      accepting=True, in_flight=2, updated=time.time())
        h3.write_json(s.status, status)
        self.assertEqual(s.observe()["in_flight"], 2)
        h3.write_json(s.status, {**status, "updated": time.time() - 60})
        with self.assertRaises(RuntimeError):
            s.freeze()
        h3.write_json(s.status, status)
        process.return_value.create_time.return_value = 2
        self.assertFalse(s.observe()["managed"])
        process.return_value.create_time.return_value = 1
        ports.return_value.add((8189, 456, "::"))
        self.assertFalse(s.observe()["managed"])
        self.assertFalse(s.command.exists())

    @mock.patch.object(image, "control_lock", return_value=nullcontext())
    def test_no_success_without_normal_shutdown_receipt(self, lock):
        s = self.service
        with mock.patch.object(s, "_change", return_value={"session": "new"}), \
                mock.patch.object(s, "_owns", return_value=False), mock.patch.object(s, "_sockets", return_value=set()):
            h3.write_json(s.status, {"session": "old", "clean_exit": True})
            with self.assertRaises(RuntimeError):
                s.stop()
            h3.write_json(s.status, {"session": "new", "clean_exit": True})
            s.stop()
        lock.assert_called_with(s.runtime)

    @skipUnless(os.name == "nt" and find_spec("filelock"), "Windows Imagen Python")
    def test_native_lock_excludes_imagen_filelock(self):
        from filelock import FileLock, Timeout
        runtime = self.service.runtime
        lock = FileLock(str(runtime / "control.lock"), timeout=0)
        with image.control_lock(runtime), self.assertRaises(Timeout):
            lock.acquire()
        with lock:
            pass

    def test_embedding_checks_cooling_and_shutdown(self):
        s = self.service
        options = mock.Mock()
        sampler = SimpleNamespace(sample=SimpleNamespace(_imagen_h3_cooling=True))
        server = mock.Mock()
        main = mock.Mock()
        main.nodes.NODE_CLASS_MAPPINGS = {"MiniMaxH3ImageConditioning": object}
        main.start_comfyui.side_effect = lambda: (asyncio.new_event_loop(), server, None)
        modules = {"main": main, "comfy": SimpleNamespace(options=options), "comfy.options": options,
                   "comfy.samplers": SimpleNamespace(KSAMPLER=sampler), "cuda_malloc": mock.Mock()}

        async def fake_server(_server, state, identity, *, prefix, port, gate_factory):
            self.assertEqual((prefix, port), ("image", 8189))
            self.assertIs(gate_factory, image_worker.ImageAdmission)
            h3.write_json(state / "image-status.json", dict(identity, ready=False, ok=True))

        with mock.patch.dict(sys.modules, modules), mock.patch.object(sys, "path", list(sys.path)), \
                mock.patch.object(sys, "argv", []), mock.patch.object(image_worker, "run_server", fake_server):
            image_worker.serve(s.state, s.project, image.comfy_args(s.project))
            self.assertTrue(h3.read_json(s.status)["clean_exit"])
            self.assertFalse((s.state / "h3-status.json").exists())
            sampler.sample._imagen_h3_cooling = False
            with self.assertRaises(RuntimeError):
                image_worker.serve(s.state, s.project, image.comfy_args(s.project))
            self.assertNotIn("clean_exit", h3.read_json(s.status))
        self.assertEqual(server.asset_manager.shutdown.call_count, 2)
        self.assertEqual(main.app.agent_host.stop.call_count, 2)


class ImageIPC(IsolatedAsyncioTestCase):
    @mock.patch.object(image_worker, "monotonic")
    async def test_history_and_image_delivery_are_protected_but_status_never_extends_grace(self, clock):
        queue = SimpleNamespace(mutex=threading.RLock(), put=mock.Mock(), get_tasks_remaining=mock.Mock(return_value=1))
        gate = image_worker.ImageAdmission(queue)
        clock.return_value = 1
        self.assertEqual(gate.count(), 1)
        queue.get_tasks_remaining.return_value = 0
        gate.apply("freeze")
        clock.return_value = 1.6
        await gate.handle(SimpleNamespace(method="GET", path="/history/job"), mock.AsyncMock())
        clock.return_value = 3.7
        self.assertFalse(gate.apply("stop"))
        await gate.handle(SimpleNamespace(method="GET", path="/api/view"), mock.AsyncMock())
        clock.return_value = 6.1
        await gate.handle(SimpleNamespace(method="GET", path="/queue"), mock.AsyncMock())
        self.assertEqual(gate.count(), 1)
        clock.return_value = 6.3
        self.assertEqual(gate.count(), 0)
        self.assertTrue(gate.apply("stop"))

    async def test_commands_are_isolated_and_wait_for_in_flight_work(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp)
            s = image.Image(state / "llm-server", state)
            queue = SimpleNamespace(mutex=threading.RLock(), put=mock.Mock(), get_tasks_remaining=mock.Mock(return_value=1))
            gate = h3_worker.Admission(queue)
            identity = dict(pid=123, born=1, session="fixture")
            h3.write_json(state / "h3-command.json", dict(session="fixture", action="freeze",
                                                           id="video", expires=time.time() + 5))
            task = asyncio.create_task(h3_worker.monitor(state, identity, gate, prefix="image"))
            await asyncio.sleep(.05)
            with mock.patch.object(s, "_owns", return_value=True), \
                    mock.patch.object(s, "_sockets", return_value={(8189, 123, "127.0.0.1")}):
                self.assertTrue(s.observe()["accepting"])
                await asyncio.to_thread(s.freeze)
                with self.assertRaises(RuntimeError):
                    await asyncio.to_thread(s._change, "stop")
                queue.get_tasks_remaining.return_value = 0
                await asyncio.to_thread(s.admit)
                await asyncio.to_thread(s.freeze)
                await asyncio.to_thread(s._change, "stop")
                await asyncio.wait_for(task, timeout=2)
            self.assertFalse((state / "h3-status.json").exists())
