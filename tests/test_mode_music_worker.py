"""Offline checks for the living controller against the AI-Music worker contract."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from scripts.mode_control import music


class MusicWorkerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.worker = music.Music(root / "controller", root)
        self.record = {"pid": 1234, "born": 42.0, "secret": "a" * 64}
        self.worker.record.write_text(json.dumps(self.record), encoding="utf-8")
        self.socket = SimpleNamespace(
            status=music.psutil.CONN_LISTEN,
            pid=1234,
            laddr=SimpleNamespace(ip="127.0.0.1", port=23765),
        )
        self.connections = self.enterContext(
            patch.object(music.psutil, "net_connections", return_value=[self.socket])
        )
        self.processes = self.enterContext(
            patch.object(music.psutil, "process_iter", return_value=[])
        )
        self.process = self.enterContext(
            patch.object(music.psutil, "Process")
        ).return_value
        self.process.create_time.return_value = 42.0
        self.process.cmdline.return_value = ["python", "-u", str(self.worker.script)]
        self.http = self.enterContext(
            patch.object(music, "HTTPConnection")
        ).return_value
        self.response = self.http.getresponse.return_value
        self.response.status = 200
        self.status = {
            "pid": 1234,
            "node": "living",
            "ready": True,
            "accepting": True,
            "running": 1,
            "queued": 2,
        }
        self.response.read.return_value = json.dumps(self.status).encode()
        self.popen = self.enterContext(patch.object(music.subprocess, "Popen"))
        self.enterContext(
            patch.object(music.subprocess, "check_output", return_value=b"<root/>")
        )

    def test_observe_valid_worker_and_loading(self):
        state = self.worker.observe()
        self.assertTrue(state["managed"] and state["accepting"])
        self.assertEqual(state["in_flight"], 3)
        self.response.read.return_value = json.dumps(
            dict(self.status, ready=False, accepting=False, running=0, queued=0)
        ).encode()
        state = self.worker.observe()
        self.assertTrue(state["managed"])
        self.assertFalse(state["ready"])

    def test_ambiguous_status_cannot_grant_admission_or_zero_jobs(self):
        for changes in (
            {"node": "study"},
            {"pid": 4321},
            {"ready": 1},
            {"ready": False},
            {"accepting": "false"},
            {"running": False},
            {"running": 2},
            {"queued": -1},
            {"queued": None},
            {"queued": False},
            {"queued": "0"},
        ):
            with self.subTest(changes=changes):
                self.response.read.return_value = json.dumps(
                    dict(self.status, **changes)
                ).encode()
                result = self.worker.observe()
                self.assertTrue(result["present"])
                self.assertFalse(
                    result["managed"] or result["ready"] or result["accepting"]
                )
                self.assertIsNone(result["in_flight"])
                with self.assertRaises(RuntimeError):
                    self.worker.freeze()
                self.assertEqual(self.http.request.call_args.args[1], "/control/status")

    def test_wrong_process_or_listener_gets_no_credentials(self):
        for change in ({"pid": 4321}, {"born": 999.0}, {"secret": "bad"}):
            self.worker.record.write_text(
                json.dumps(dict(self.record, **change)), encoding="utf-8"
            )
            with self.assertRaises(RuntimeError):
                self.worker.admit()
        self.worker.record.write_text(json.dumps(self.record), encoding="utf-8")
        self.socket.laddr.ip = "0.0.0.0"
        with self.assertRaises(RuntimeError):
            self.worker.freeze()
        self.socket.laddr.ip = "127.0.0.1"
        self.process.cmdline.return_value = ["python", "another.py"]
        with self.assertRaises(RuntimeError):
            self.worker.freeze()
        with self.assertRaises(RuntimeError):
            self.worker.forward("GET", "/jobs", None)
        self.http.request.assert_not_called()

    def test_stop_rechecks_ownership_after_status(self):
        self.response.read.return_value = json.dumps(
            dict(self.status, accepting=False, running=0, queued=0)
        ).encode()
        self.connections.side_effect = [[self.socket], [self.socket], []]
        with self.assertRaises(RuntimeError):
            self.worker.stop()
        self.http.request.assert_called_once()
        self.assertEqual(self.http.request.call_args.args[1], "/control/status")

    def test_stop_requires_frozen_empty_worker(self):
        for changes in (
            {"accepting": True, "running": 0, "queued": 0},
            {"accepting": False, "running": 1, "queued": 0},
            {"accepting": False, "running": 0, "queued": 1},
        ):
            self.response.read.return_value = json.dumps(
                dict(self.status, **changes)
            ).encode()
            with self.assertRaises(RuntimeError):
                self.worker.call("stop")
            self.assertEqual(self.http.request.call_args.args[1], "/control/status")
        self.response.read.return_value = json.dumps(
            dict(self.status, accepting=False, running=0, queued=0)
        ).encode()
        self.worker.call("stop")
        self.assertEqual(self.http.request.call_args.args[1], "/control/stop")

    def install(self):
        for path in (
            self.worker.python,
            self.worker.script,
            self.worker.script.with_name("node_profile.py"),
            self.worker.script.with_name("timing.py"),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        models = self.worker.base / "models"
        files = dict.fromkeys(
            (
                "lm/model.safetensors",
                "dit/weights.safetensors",
                "decoder/weights.safetensors",
            ),
            1,
        )
        for name in files:
            path = models / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
        manifest = models / "verified.json"
        manifest.write_text(json.dumps(files), encoding="utf-8")
        return manifest, files

    def test_preflight_refuses_missing_modules_and_invalid_manifest(self):
        manifest, files = self.install()
        for key, size in (
            ("../src/service.py", 1),
            ("lm/model.safetensors", True),
            ("dit/weights.safetensors", 0),
        ):
            manifest.write_text(json.dumps({**files, key: size}), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                self.worker.preflight()
        manifest.write_text(json.dumps(files), encoding="utf-8")
        self.worker.script.with_name("node_profile.py").unlink()
        with self.assertRaises(RuntimeError):
            self.worker.preflight()

    def test_preflight_catches_relative_video_commands_and_log_failure(self):
        self.install()
        for arg in ("run_film.py", r".\H3_PIPELINE.PY", "subfolder/Run_Film.py"):
            self.processes.return_value = [
                SimpleNamespace(info={"name": "python.exe", "cmdline": [arg]})
            ]
            with self.assertRaisesRegex(RuntimeError, "影片批次"):
                self.worker.preflight()
        self.processes.return_value = []
        (self.worker.base / "logs").touch()
        with self.assertRaisesRegex(RuntimeError, "日志"):
            self.worker.preflight()

    def test_start_pins_node_and_creates_log_without_using_a_real_worker(self):
        self.install()
        self.popen.return_value.poll.return_value = 1
        with (
            patch.dict(os.environ, AI_MUSIC_NODE="study"),
            patch.object(self.worker, "observe", return_value={"present": False}),
            patch.object(music, "check_music_gpu_processes", Mock()),
            self.assertRaisesRegex(RuntimeError, "ACE"),
        ):
            self.worker.start()
        self.assertTrue((self.worker.base / "logs/service.log").is_file())
        self.assertEqual(self.popen.call_args.kwargs["env"]["AI_MUSIC_NODE"], "living")
