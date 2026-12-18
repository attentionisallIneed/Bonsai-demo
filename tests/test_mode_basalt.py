"""Exercise admission at the HTTP boundary, without a GPU or any real endpoint."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts.mode_control import basalt


class GateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.gate = basalt._Gate()
        self.slots = {"active": 0, "queue_depth": 0}
        service = SimpleNamespace(loading=False, booting=False, loaded=lambda: True,
                                  external_sleep=False, slot_stats=lambda: self.slots)
        self.gate.router = SimpleNamespace(registering=False, services=[service], stopping=False,
                                           front=service, running=0, queue=[], cv=threading.Condition())
        self.entered, self.release = threading.Event(), threading.Event()
        owner = self

        class Stub(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, status, *args):
                self.send_response(status)
                self.end_headers()

            def do_GET(self):
                self._json(200)

            def do_POST(self):
                if self.path == "/stream":
                    owner.entered.set()
                    owner.release.wait(5)
                self._json(200)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.gate.handler(Stub, {"/sleep"}))
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": .01},
                         daemon=True).start()
        self.addCleanup(self.server.shutdown)

    def request(self, path, method="GET", headers=None):
        with closing(http.client.HTTPConnection(*self.server.server_address, timeout=6)) as conn:
            conn.request(method, path, headers=headers or {})
            return conn.getresponse().status

    def test_rejects_before_verification_and_unauthorized_probe(self):
        with self.assertRaises(RuntimeError):
            self.gate.apply("admit", {})
        self.assertEqual(self.request("/health"), 503)
        self.assertEqual(self.request("/props", headers={"X-Mode-Probe": "guessed"}), 503)
        self.assertEqual(self.request("/props", headers={"X-Mode-Probe": self.gate.probe_header}), 200)
        self.assertEqual(self.request("/sleep", "POST", {"X-Mode-Probe": self.gate.probe_header}), 503)

    def test_freeze_drains_existing_request_without_replay(self):
        self.gate.receipt = {"request_id": "fixture"}
        self.gate.apply("admit", {})
        self.assertEqual(self.request("/health"), 200)
        self.assertEqual(self.request("/sleep/?force=1", "POST"), 503)
        with ThreadPoolExecutor(1) as pool:
            live = pool.submit(self.request, "/stream", "POST")
            self.assertTrue(self.entered.wait(2))
            self.gate.apply("freeze", {})
            self.assertEqual(self.request("/health"), 503)
            self.assertEqual(self.request("/v1/chat/completions", "POST"), 503)
            self.assertEqual(self.gate.sample(), (True, 1))
            with self.assertRaises(RuntimeError):
                self.gate.apply("stop", {})
            self.release.set()
            self.assertEqual(live.result(), 200)
        self.slots["queue_depth"] = 1
        with self.assertRaises(RuntimeError):
            self.gate.apply("stop", {})
        self.slots["queue_depth"] = 0
        self.gate.apply("admit", {})
        self.assertEqual(self.request("/health"), 200)

    def test_foreign_listener_never_receives_commands(self):
        client = basalt.Basalt(Path.cwd(), Path(self.tmp.name))
        with patch.object(basalt, "PORT", self.server.server_port):
            self.assertTrue(client.observe()["present"])
            self.assertFalse(client.observe()["managed"])
            self.assertIsNone(client.observe()["in_flight"])
            for call in (client.freeze, client.stop, client.admit, client.probe):
                with self.assertRaises(RuntimeError):
                    call()
            self.assertFalse((client.directory / basalt.COMMAND).exists())

    def test_stale_or_wrong_creation_time_does_not_claim_process(self):
        client = basalt.Basalt(Path.cwd(), Path(self.tmp.name))
        with patch.object(basalt, "PORT", self.server.server_port):
            info = dict(pid=os.getpid(), created=-1, instance_id="fixture", stamp=time.monotonic())
            basalt._write(client.directory / basalt.STATUS, info)
            self.assertFalse(client.observe()["managed"])
            info.update(stamp=time.monotonic() - 10)
            basalt._write(client.directory / basalt.STATUS, info)
            with patch.object(client, "_identity", return_value=True):
                self.assertFalse(client.observe()["managed"])


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name == "nt" and (ROOT / basalt.DIST / "serve/server.py").is_file(),
                     "local Basalt Python server required for its CPU mock")
class InstalledServerTest(unittest.TestCase):
    def test_cpu_mock_worker_identity_probe_freeze_and_stop(self):
        # Exercise the installed Python HTTP server with its own CPU-only
        # MockEngine, an ephemeral port and a temporary launcher. No GPU
        # executable, real model, service credential or production IPC file.
        with tempfile.TemporaryDirectory() as tmp, closing(socket.socket()) as reserve:
            reserve.bind(("127.0.0.1", 0))
            port = reserve.getsockname()[1]
            self.assertGreater(port, 1024)
            self.assertNotIn(port, (8081, 8082, 8192, 17863))
            work = Path(tmp).resolve()
            script = work / "scripts/mode_control/test_worker.py"
            script.parent.mkdir(parents=True)
            script.write_text(f"""
from pathlib import Path
import json
import sys
import threading
sys.path.insert(0, {str(ROOT)!r})
from scripts.mode_control import basalt
basalt.DIST = Path({str(ROOT / basalt.DIST)!r})
basalt.SCRIPT = Path(__file__).resolve()
basalt.PORT = {port}
timer = threading.Timer(25, basalt._thread.interrupt_main)
timer.daemon = True
timer.start()
basalt._worker(Path(sys.argv[2]), sys.argv[3], json.loads(sys.argv[4]))
""", encoding="utf-8")
            (work / "run_qwen4_basalt.py").write_text(f"""
import sys
from serve import server
from serve.engine.mock import MockEngine
MockEngine.model_path = sys.argv[2]
sys.argv = ["test", "--mock-engine", "--host", "127.0.0.1", "--port", "{port}",
            "--script", "OK", "--temperature", "1", "--alias", "qwen4-35b-a3b",
            "--api-key", "fixture"]
sys.exit(server.main())
""", encoding="utf-8")
            models = work / "models/qwen4-basalt"
            models.mkdir(parents=True)
            (models / basalt.MODELS["Original"]).touch()
            settings = dict(variant="Original", context=32768, budget=-1, temperature=1.0)
            instance = "fixture"
            client = basalt.Basalt(work, work)
            reserve.close()
            with patch.object(basalt, "PORT", port), patch.object(basalt, "SCRIPT", script):
                cmd = [sys.executable, "-B", "-u", str(script), "--worker", str(work),
                       instance, json.dumps(settings)]
                proc = subprocess.Popen(cmd, cwd=work, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        creationflags=subprocess.CREATE_NO_WINDOW)
                try:
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline and proc.poll() is None:
                        if client.observe()["ready"]:
                            break
                        time.sleep(.1)
                    self.assertTrue(client.observe()["ready"])
                    with self.assertRaises(RuntimeError):
                        client.admit()
                    self.assertGreater(client.probe()["completion_tokens"], 0)
                    client.admit()
                    self.assertTrue(client.observe()["accepting"])
                    client.freeze()
                    self.assertFalse(client.observe()["accepting"])
                finally:
                    if proc.poll() is None and client.observe()["managed"]:
                        client.freeze()
                        client.stop()
                    output, _ = proc.communicate(timeout=35)
                    if proc.returncode:
                        self.fail(output.decode("utf-8", "replace")[-1500:])
                self.assertFalse(client.observe()["present"])
                self.assertIn(b"[server] stopped", output)
