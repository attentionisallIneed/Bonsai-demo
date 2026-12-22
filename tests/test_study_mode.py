"""Simulate the study PC's local switches without hardware, services or installed extras."""
import importlib.util
from itertools import count
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, Mock, call, patch


class StudyModeTests(unittest.TestCase):
    def setUp(self):
        tests = Path(__file__).resolve().parent
        tmp = TemporaryDirectory(dir=tests)
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        self.h3 = Mock(RUNTIME=work / "runtime")
        self.h3.status.return_value = {"state": "stopped"}
        self.h3.control.side_effect = self.control
        self.ps = Mock(Error=OSError)
        self.ps.Process.side_effect = lambda pid: Mock(**{
            "name.return_value": {11: "llama-server.exe", 12: "frpc.exe"}.get(pid, "other.exe")})
        modules = {"comfy_control": self.h3, "psutil": self.ps,
                   "filelock": Mock(FileLock=MagicMock(), Timeout=TimeoutError)}
        path = tests.parent / "scripts/qwen4_3060/study_mode.py"
        spec = importlib.util.spec_from_file_location("study_mode", path)
        self.m = m = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, modules), patch.object(sys, "path", sys.path.copy()), patch.dict(os.environ):
            spec.loader.exec_module(m)
        m.WORK = m.RESIDENT = work
        m.STOP = work / "stop"
        m.IMAGEN = work / "imagen"
        m.subprocess = Mock()
        m.time = Mock()
        m.time.time.return_value = 1000
        m.time.monotonic.side_effect = count(step=3)
        m.time.sleep.side_effect = lambda _: self.llm("paused" if m.STOP.exists() else "ready")
        m.check_image_install = Mock()
        m.idle_slot = Mock(return_value=True)
        self.llm()

    def llm(self, state="ready", *, owner=11, **overrides):
        data = dict(state=state, pid=11, frpc=12, busy=False, at=1000)
        (self.m.RESIDENT / "status.json").write_text(json.dumps({**data, **overrides}))
        listener = Mock(status="LISTEN", pid=owner, **{"laddr.port": 18081})
        self.ps.net_connections.return_value = [listener] if state == "ready" else []

    def control(self, action):
        self.assertTrue(self.m.STOP.exists())
        self.assertEqual(self.m.read_llm()["state"], "paused")
        self.h3.status.return_value = {"state": {"start": "running", "stop": "stopped"}[action]}
        return self.h3.status.return_value

    def switch(self, target):
        return self.m.switch(target, Mock())

    def test_busy_stale_foreign_and_loading_cannot_be_paused(self):
        for override in ({"busy": True}, {"at": 979}, {"owner": 99}, {"owner": 99, "pid": 99},
                         {"state": "retry"}):
            with self.subTest(override=override):
                self.llm(**override)
                with self.assertRaises(self.m.Blocked):
                    self.switch("image")
                self.assertFalse(self.m.STOP.exists())
        self.h3.control.assert_not_called()

    def test_second_probe_busy_or_worker_cancels(self):
        self.m.idle_slot.side_effect = [True, False, True, True]
        with self.assertRaises(self.m.Blocked):
            self.switch("image")
        self.assertFalse(self.m.STOP.exists())
        self.m.time.sleep.side_effect = lambda _: self.m.STOP.unlink(missing_ok=True)
        with self.assertRaises(self.m.Blocked):
            self.switch("image")
        self.h3.control.assert_not_called()

    def test_switch_to_image_then_back_waits_for_each_worker(self):
        self.switch("image")
        self.m.FileLock.assert_called_once_with(str(self.h3.RUNTIME / "control.lock"), timeout=0)
        self.assertEqual(self.m.snapshot()["mode"], "image")
        self.switch("llm")
        self.assertEqual(self.h3.control.call_args_list, [call("start"), call("stop")])
        self.assertFalse(self.m.STOP.exists())
        self.assertEqual(self.m.snapshot()["mode"], "llm")
        self.m.subprocess.run.assert_not_called()

    def test_queue_batch_or_unconfirmed_worker_blocks_resume(self):
        self.m.STOP.touch()
        self.llm("paused")
        for status in (dict(state="running", active=True), dict(state="running", batches=1),
                       dict(state="starting"), dict(state="unknown")):
            with self.subTest(status=status):
                self.h3.status.return_value = status
                with self.assertRaises(self.m.Blocked):
                    self.switch("llm")
                self.assertTrue(self.m.STOP.exists())
        self.h3.control.assert_not_called()

    def test_failed_start_restores_llm_only_if_h3_is_gone(self):
        self.h3.control.side_effect = RuntimeError("startup failed")
        with self.assertLogs(level="WARNING"), self.assertRaises(self.m.Blocked):
            self.switch("image")
        self.assertEqual(self.m.snapshot()["mode"], "llm")
        self.h3.control.side_effect = lambda _: self.control("start") | {"state": "starting"}
        with self.assertLogs(level="WARNING"), self.assertRaises(self.m.Blocked):
            self.switch("image")
        self.assertTrue(self.m.STOP.exists())
        self.assertEqual(self.m.read_llm()["state"], "paused")

    def test_failed_start_from_idle_does_not_unpause_qwen(self):
        self.switch("idle")
        self.h3.control.side_effect = RuntimeError("startup failed")
        with self.assertLogs(level="WARNING"), self.assertRaises(self.m.Blocked):
            self.switch("image")
        self.assertEqual(self.m.snapshot()["mode"], "idle")

    def test_conflict_or_unconfirmed_h3_exit_preserves_workers(self):
        self.h3.status.return_value = {"state": "running"}
        with self.assertRaises(self.m.Blocked):
            self.switch("idle")
        self.h3.control.assert_not_called()
        self.m.STOP.touch()
        self.llm("paused")
        self.h3.control.side_effect = lambda _: {"state": "stopped"}  # live status still running
        with self.assertRaises(self.m.Blocked):
            self.switch("llm")
        self.assertTrue(self.m.STOP.exists())

    def test_legacy_actions_never_stop_h3_or_run_both(self):
        self.switch("stop-llm")
        self.assertEqual(self.m.snapshot()["mode"], "idle")
        self.h3.status.return_value = {"state": "running"}
        self.switch("stop-llm")
        with self.assertRaises(self.m.Blocked):
            self.switch("start-llm")
        self.assertTrue(self.m.STOP.exists())
        self.h3.control.assert_not_called()
        self.h3.status.return_value = {"state": "stopped"}
        self.switch("start-llm")
        self.assertEqual(self.m.snapshot()["mode"], "llm")
