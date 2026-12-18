"""Publication must depend on authenticated inference and complete target-host timings."""
import json
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from scripts.qwen4_3060 import deploy


class GateTests(unittest.TestCase):
    def test_optional_prompt_cache_budget(self):
        self.assertEqual(deploy.cache_options(None), [])
        self.assertEqual(deploy.cache_options(0), ["--cache-ram", "0"])
        self.assertEqual(deploy.cache_options(2560), ["--cache-ram", "2560"])
        for invalid in (-1, 32769):
            with self.assertRaises(ValueError):
                deploy.cache_options(invalid)

    def test_persistent_key_and_frp_settings(self):
        with TemporaryDirectory() as folder:
            folder = Path(folder)
            key = deploy.api_key(folder / "api.key")
            self.assertEqual(deploy.api_key(folder / "api.key"), key)
            with self.assertRaises(RuntimeError):
                deploy.frp_settings(folder)
            config = folder / "qwen4-3060.frp.json"
            config.write_text(json.dumps({"serverAddr": "localhost", "token": "local-only"}))
            self.assertEqual(deploy.frp_settings(folder)["QWEN3060_FRP_TOKEN"], "local-only")
            config.write_text(json.dumps({"serverAddr": "localhost", "token": "invalid\nvalue"}))
            with self.assertRaises(ValueError):
                deploy.frp_settings(folder)

    def test_frp_registration_and_sse_required(self):
        with TemporaryDirectory() as folder, ExitStack() as stack:
            run = Path(folder)
            log = run / "tunnel.log"
            proc = Mock()
            proc.poll.return_value = None
            stack.enter_context(patch.object(deploy, "WORK", run))
            stack.enter_context(patch.object(deploy, "start_frp", return_value=proc))
            probe = stack.enter_context(patch.object(deploy, "verify_api"))
            stream = stack.enter_context(patch.object(deploy, "chat", return_value="wrong"))
            args = (stack, "test-key", {}, run, proc, {"test": "settings"})
            log.write_text("[qwen4-3060] start error: port already used")
            with self.assertRaises(RuntimeError):
                deploy.publish(*args)
            probe.assert_not_called()
            log.write_text("[qwen4-3060] start proxy success")
            with self.assertRaises(RuntimeError):
                deploy.publish(*args)
            stream.return_value = "42"
            self.assertEqual(deploy.publish(*args), (proc, deploy.PUBLIC))
            probe.assert_called_with(deploy.PUBLIC, "test-key")
            stream.assert_called_with(deploy.PUBLIC, "test-key", stream=True)

    def test_auth_and_answer(self):
        denied = HTTPError("http://localhost", 401, "Unauthorized", {}, None)
        answer = {"model": deploy.ALIAS, "choices": [{"finish_reason": "stop", "message": {"content": "42"}}]}
        with patch.object(deploy, "chat", side_effect=[denied, answer]) as call:
            deploy.verify_api("http://localhost", "test-key")
            self.assertEqual(call.call_args_list[-1].args, ("http://localhost", "test-key"))
        with patch.object(deploy, "chat", return_value=answer), self.assertRaises(RuntimeError):
            deploy.verify_api("http://localhost", "test-key")
        answer["model"] = "unrelated-server"
        with patch.object(deploy, "chat", side_effect=[denied, answer]), self.assertRaises(RuntimeError):
            deploy.verify_api("http://localhost", "test-key")

    def test_benchmark_gate(self):
        with TemporaryDirectory() as folder, patch.object(deploy.subprocess, "run") as proc:
            proc.return_value.returncode = 0
            run = Path(folder)
            summary = {"complete_count": 3, "retrieval_passed": 3,
                       "server_decode_tps": {"p50": 8, "count": 3},
                       "server_prompt_tps": {"p50": 80}, "ttft_sec": {"p50": 0.5}}
            def save():
                (run / "benchmark.json").write_text(json.dumps({"aggregates": [{"summary": summary}]}))
            save()
            deploy.benchmark("llama-server", "test-key", run, 8)
            for field, value in (("complete_count", 2), ("retrieval_passed", 1),
                                 ("server_decode_tps", {"count": 2, "p50": 60}),
                                 ("server_decode_tps", {"count": 3, "p50": 7.9})):
                with self.subTest(field=field), patch.dict(summary, {field: value}):
                    save()
                    with self.assertRaises(RuntimeError):
                        deploy.benchmark("llama-server", "test-key", run, 8)
