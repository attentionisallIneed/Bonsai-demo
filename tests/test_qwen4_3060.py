"""Publication must depend on authenticated inference and complete target-host timings."""
import base64
import json
import struct
import zlib
from contextlib import ExitStack
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from scripts.qwen4_3060 import deploy


class GateTests(unittest.TestCase):
    def test_projector_selection(self):
        self.assertEqual(deploy.vision_args("off"), ["--no-mmproj"])
        with self.assertRaises(ValueError):
            deploy.vision_args("unknown")
        with TemporaryDirectory() as tmp, patch.object(deploy, "MODELS", Path(tmp)), \
                patch.dict(deploy.ASSETS, {"mmproj": ["projector.gguf", 4, ""]}):
            projector = Path(tmp) / "projector.gguf"
            with self.assertRaises(ValueError):
                deploy.vision_args("cpu")
            projector.write_bytes(b"bad")
            with self.assertRaises(ValueError):
                deploy.vision_args("cpu")
            projector.write_bytes(b"GGUF")
            for mode, placement in [("cpu", "--no-mmproj-offload"), ("gpu", "--mmproj-offload")]:
                cmd = deploy.server_command("server", "model", "key", context=65536, reserve_mib=768,
                                            cache_ram_mib=2560, vision=mode)
                self.assertNotIn("--no-mmproj", cmd)
                self.assertEqual(cmd[cmd.index("--mmproj")+1], projector)
                self.assertIn(placement, cmd)

    def test_vision_readiness_requires_true(self):
        with patch.object(deploy.request, "build_opener") as build:
            fetch = build.return_value.open
            for value in (False, None, "false", 1):
                fetch.return_value = BytesIO(json.dumps({"modalities": {"vision": value}}).encode())
                with self.assertRaises(RuntimeError):
                    deploy.verify_vision("test")
            fetch.return_value = BytesIO(b'{"modalities":{"vision":true}}')
            deploy.verify_vision("test")
            self.assertIsInstance(build.call_args.args[0], deploy.NoRedirect)

    def test_direct_template_is_scoped_and_rejects_drift(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            model = folder / "model.gguf"
            key = b"tokenizer.chat_template"
            value = (deploy.EFFORT_HEADER + "\n{{- render_tools(tools) -}}").encode()
            raw = (len(key).to_bytes(8, "little") + key + (8).to_bytes(4, "little")
                   + len(value).to_bytes(8, "little") + value)
            model.write_bytes(raw)
            with self.assertRaisesRegex(ValueError, "Unknown"):
                deploy.direct_template(model, folder)
            with patch.object(deploy, "TEMPLATE_SHA256", deploy.hashlib.sha256(value).hexdigest()):
                text = deploy.direct_template(model, folder).read_text()
            self.assertIn(r"{%- if effort == 'off' -%}{{- '\nAnswer directly.' -}}{%- endif -%}", text)
            self.assertEqual(text.splitlines()[0], deploy.EFFORT_HEADER)
            self.assertTrue(text.endswith("{{- render_tools(tools) -}}"))
            self.assertEqual(model.read_bytes(), raw)

    def test_stock_template_flag(self):
        with patch.object(deploy, "deploy") as run, patch.object(deploy.sys, "platform", "win32"):
            for flags in ([], ["--stock-template"]):
                with patch.object(deploy.sys, "argv", ["deploy.py", *flags]):
                    deploy.main()
                    self.assertEqual(run.call_args.args[0].stock_template, bool(flags))

    def test_single_slot_profile(self):
        for cache in (0, 1024, 8192):
            cmd = deploy.server_command("llama-server", "model", "secret-file", context=65536,
                                        reserve_mib=768, cache_ram_mib=cache)
            for flag, value in (("-c", "65536"), ("-np", "1"), ("--fit-target", "768"),
                                ("--cache-type-k", "f16"), ("--cache-type-v", "f16"),
                                ("--ctx-checkpoints", "32"),
                                ("--cache-ram", str(cache)), ("--host", "127.0.0.1"),
                                ("--port", "18081"), ("--api-key-file", "secret-file")):
                self.assertEqual(cmd.count(flag), 1)
                self.assertEqual(cmd[cmd.index(flag) + 1], value)
            self.assertNotIn("--no-kv-unified", cmd)
            self.assertNotIn("--no-cache-idle-slots", cmd)

    def test_parallel_profile_preserves_each_context(self):
        cmd = deploy.server_command("llama-server", "model", "secret-file", context=65536,
                                    reserve_mib=768, cache_ram_mib=0, parallel=2,
                                    kv_type="q8_0", ctx_checkpoints=2)
        for flag, value in (("-c", "131072"), ("-np", "2"), ("--cache-ram", "0"),
                            ("--cache-type-k", "q8_0"), ("--cache-type-v", "q8_0"),
                            ("--ctx-checkpoints", "2")):
            self.assertEqual(cmd.count(flag), 1)
            self.assertEqual(cmd[cmd.index(flag) + 1], value)
        self.assertIn("--no-kv-unified", cmd)
        self.assertIn("--no-cache-idle-slots", cmd)

    def test_profile_cli_validation(self):
        with patch.object(deploy, "deploy") as run, patch.object(deploy.sys, "platform", "win32"):
            with patch.object(deploy.sys, "argv", ["deploy.py", "--parallel", "2", "--kv-type",
                                                   "q8_0", "--ctx-checkpoints", "0"]):
                deploy.main()
            args = run.call_args.args[0]
            self.assertEqual((args.parallel, args.kv_type, args.ctx_checkpoints), (2, "q8_0", 0))
            for flag, value in (("--parallel", "3"), ("--kv-type", "unsupported"),
                                ("--ctx-checkpoints", "-1"), ("--ctx-checkpoints", "33")):
                with self.subTest(flag=flag, value=value), patch.object(deploy.sys, "stderr", StringIO()):
                    with patch.object(deploy.sys, "argv", ["deploy.py", flag, value]), self.assertRaises(SystemExit):
                        deploy.main()
            run.assert_called_once()

    def test_verify_slots_checks_every_window(self):
        with patch.object(deploy.request, "build_opener") as build:
            fetch = build.return_value.open
            fetch.return_value = BytesIO(b'[{"n_ctx":65536},{"n_ctx":65536}]')
            deploy.verify_slots("test-key", 65536, 2)
            req = fetch.call_args.args[0]
            self.assertEqual(req.full_url, deploy.LOCAL + "/slots")
            self.assertEqual(req.get_header("Authorization"), "Bearer test-key")
            self.assertIsInstance(build.call_args.args[0], deploy.NoRedirect)
            for slots in ([{"n_ctx": 131072}], [{"n_ctx": 65536}, {"n_ctx": 32768}],
                          [{"n_ctx": 65536}, {}]):
                with self.subTest(slots=slots), self.assertRaises(RuntimeError):
                    fetch.return_value = BytesIO(json.dumps(slots).encode())
                    deploy.verify_slots("test-key", 65536, 2)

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


def color_uri(rgb):
    """Small, deterministic RGB test fixture, no image decoder dependency."""
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))
    header = struct.pack(">IIBBBBB", 224, 224, 8, 2, 0, 0, 0)
    pixels = (b"\0" + bytes(rgb) * 224) * 224
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) +
           chunk(b"IDAT", zlib.compress(pixels)) + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


@unittest.skipUnless(deploy.os.environ.get("QWEN3060_VISION_LIVE") == "1", "requires local vision")
class LiveVisionTests(unittest.TestCase):
    def test_image_colors(self):
        key = (Path(deploy.os.environ["LOCALAPPDATA"]) / "Qwen4-3060/api.key").read_text().strip()
        deploy.verify_vision(key)
        client = deploy.request.build_opener(deploy.NoRedirect())
        headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
        for rgb, expected in [((0, 0, 255), "blue"), ((255, 0, 0), "red")]:
            with client.open(deploy.request.Request(deploy.LOCAL + "/slots", headers=headers), timeout=5) as r:
                if any(s["is_processing"] for s in json.load(r)):
                    self.skipTest("local slot busy")
            body = {"model": deploy.ALIAS, "temperature": 0, "max_tokens": 24,
                    "messages": [{"role": "user", "content": [
                        {"type": "image_url", "image_url": {"url": color_uri(rgb)}},
                        {"type": "text", "text": "What color is this image? One English word only."}]}]}
            req = deploy.request.Request(deploy.LOCAL + "/v1/chat/completions",
                                         data=json.dumps(body).encode(), headers=headers)
            with client.open(req, timeout=90) as r:
                answer = json.load(r)
            output = answer["choices"][0]["message"]["content"].strip().lower().rstrip(".")
            print("vision:", output, "timings:", answer.get("timings"))
            self.assertEqual(output, expected)


@unittest.skipUnless(deploy.os.environ.get("QWEN3060_LIVE") == "1", "requires an idle local RTX 3060")
class LiveTemplateTests(unittest.TestCase):
    def test_answer_channels(self):
        keyfile = Path(deploy.os.environ["LOCALAPPDATA"]) / "Qwen4-3060" / "api.key"
        headers = {"Authorization": "Bearer " + keyfile.read_text().strip(),
                   "Content-Type": "application/json"}
        client = deploy.request.build_opener(deploy.NoRedirect())
        slots = deploy.request.Request(deploy.LOCAL + "/slots", headers=headers)
        with client.open(slots, timeout=5) as response:
            if any(s["is_processing"] for s in json.load(response)):
                self.skipTest("local slot busy")
        for stream, settings, thinking in [
            (True, {}, False), (False, {"reasoning_effort": "none"}, False),
            (True, {"chat_template_kwargs": {"enable_thinking": True}, "reasoning_effort": "low"}, True),
        ]:
            with self.subTest(stream=stream, thinking=thinking):
                body = {"model": deploy.ALIAS, "messages": [
                    {"role": "user", "content": "Reply with exactly DIAGNOSTIC_OK."}],
                    "temperature": 0, "max_tokens": 64, "stream": stream, **settings}
                req = deploy.request.Request(deploy.LOCAL + "/v1/chat/completions",
                                             data=json.dumps(body).encode(), headers=headers)
                with client.open(req, timeout=30) as response:
                    if stream:
                        events = [line[5:].strip() for line in response if line.startswith(b"data:")]
                        self.assertEqual(events[-1], b"[DONE]")
                        choices = [c for e in events[:-1] for c in json.loads(e)["choices"]]
                        parts = [c["delta"] for c in choices]
                    else:
                        choices = json.load(response)["choices"]
                        parts = [choices[0]["message"]]
                self.assertEqual(choices[-1]["finish_reason"], "stop")
                self.assertEqual("".join(p.get("content") or "" for p in parts), "DIAGNOSTIC_OK")
                self.assertEqual(any(p.get("reasoning_content") for p in parts), thinking)
