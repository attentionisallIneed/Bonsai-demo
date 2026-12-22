"""Exercise the resident's final pause decision without a live task, files or HTTP."""
import importlib.util
from io import BytesIO
import json
import os
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

from scripts.qwen4_3060 import deploy


class PauseTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("resident", deploy.HERE / "resident.py")
        self.worker = importlib.util.module_from_spec(spec)
        # resident normally creates its work directory and sets NO_PROXY on import.
        with patch.dict(sys.modules, {"deploy": deploy, "msvcrt": Mock()}), \
                patch.dict(os.environ, {"LOCALAPPDATA": "dummy"}), patch.object(deploy, "WORK", MagicMock()):
            spec.loader.exec_module(self.worker)
        self.worker.stop = Mock()
        self.server = Mock()
        self.server.poll.return_value = None
        opener = patch.object(self.worker.request, "build_opener")
        self.build = opener.start()
        self.addCleanup(opener.stop)
        self.fetch = self.build.return_value.open

    def decide(self, slots, status=200):
        response = BytesIO(json.dumps(slots).encode())
        response.status = status
        self.fetch.return_value = response
        return self.worker.should_pause(self.server, True, "test-only")

    def test_idle_recheck_uses_local_authenticated_request(self):
        self.assertTrue(self.decide([{"is_processing": False}]))
        self.worker.stop.unlink.assert_not_called()
        proxy, redirects = self.build.call_args.args
        self.assertEqual(proxy.proxies, {})
        self.assertIsInstance(redirects, deploy.NoRedirect)
        req = self.fetch.call_args.args[0]
        self.assertEqual(req.full_url, "http://127.0.0.1:18081/slots")
        self.assertEqual(req.get_header("Authorization"), "Bearer test-only")
        self.assertEqual(self.fetch.call_args.kwargs["timeout"], 2)

    def test_busy_or_uncertain_cancels_only_requested_pause(self):
        for slots in ([], {}, [None], [{}], [{"is_processing": False}] * 2,
                      *([{"is_processing": value}] for value in (True, None, 0, "false"))):
            with self.subTest(slots=slots), self.assertLogs(level="WARNING"):
                self.worker.stop.unlink.reset_mock()
                self.assertFalse(self.decide(slots))
                self.worker.stop.unlink.assert_called_once()
        with self.assertLogs(level="WARNING"):
            self.assertFalse(self.decide([{"is_processing": False}], status=206))

    def test_failed_probe_does_not_log_secrets(self):
        self.fetch.side_effect = TimeoutError("test-only")
        with self.assertLogs(level="WARNING") as log:
            self.assertFalse(self.worker.should_pause(self.server, True, "test-only"))
        self.worker.stop.unlink.assert_called_once()
        self.assertNotIn("test-only", str(log.output))

    def test_paused_loading_and_exited_keep_marker_without_http(self):
        self.assertTrue(self.worker.should_pause(None, True, None))
        self.assertTrue(self.worker.should_pause(self.server, False, None))
        self.server.poll.return_value = 1
        self.assertTrue(self.worker.should_pause(self.server, True, None))
        self.build.assert_not_called()
        self.worker.stop.unlink.assert_not_called()

    def test_probe_cannot_consume_new_request_or_stop_after_resume(self):
        self.worker.stop.stat.side_effect = [Mock(), Mock(), Mock(), FileNotFoundError()]
        self.assertFalse(self.decide([{"is_processing": True}]))
        self.assertFalse(self.decide([{"is_processing": False}]))
        self.worker.stop.unlink.assert_not_called()

    def test_server_exits_during_recheck(self):
        self.server.poll.side_effect = [None, 1]
        self.fetch.side_effect = ConnectionError()
        self.assertTrue(self.worker.should_pause(self.server, True, "test-only"))
        self.worker.stop.unlink.assert_not_called()
