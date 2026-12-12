"""Publication must depend on authenticated inference and complete target-host timings."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from scripts.qwen4_3060 import deploy


class GateTests(unittest.TestCase):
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
