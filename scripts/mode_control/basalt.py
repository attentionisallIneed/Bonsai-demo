"""Run the installed Basalt launcher with a request gate in its own process.

Commands and acknowledgements are local, generation-scoped files in the
controller's private directory. The inference port has no control endpoint.
"""
from __future__ import annotations

import _thread
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import runpy
import secrets
import subprocess
import sys
import threading
import time

import psutil


PORT = 8082
SCRIPT = Path(__file__).resolve()
DIST = Path("bin/basalt-0.7.2/basalt-v0.7.2-windows-x64")
MODELS = {
    "Original": "Qwen4-35B-A3B-NVFP4.basalt",
    "Uncensored": "Qwen4-35B-A3B-Uncensored-NVFP4.basalt",
}
STATUS = "basalt-worker.json"
COMMAND = "basalt-command.json"


def _read(path):
    try:
        obj = json.loads(path.read_bytes())
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj), encoding="utf-8")
    for attempt in range(10):
        try:
            tmp.replace(path)
            return
        except PermissionError:  # Windows can briefly deny rename during a read.
            if attempt == 9:
                raise
            time.sleep(.02)


def _owners():
    return {sock.pid for sock in psutil.net_connections("tcp")
            if sock.status == psutil.CONN_LISTEN and sock.laddr.port == PORT}


def _arguments(root, settings):
    model = root / "models/qwen4-basalt" / MODELS[settings["variant"]]
    if not model.is_file():
        raise RuntimeError("缺少所选的 Basalt 模型文件。")
    args = ["--model", str(model), "--max-context", str(int(settings["context"])),
            "--temperature", str(float(settings["temperature"]))]
    budget = int(settings["budget"])
    if budget == 0:
        args += ["--reasoning-effort", "none"]
    elif budget > 0:
        args += ["--reasoning-budget-tokens", str(budget)]
    return args


class Basalt:
    """Synchronous client. The controller serializes all mutating operations."""

    def __init__(self, root: Path, state_dir: Path):
        self.root = Path(root).resolve()
        self.directory = Path(state_dir).resolve()

    def _identity(self, state):
        try:
            process = psutil.Process(state["pid"])
            args = process.cmdline()
            return (process.create_time() == state["created"] and
                    args[-5:-1] == [str(SCRIPT), "--worker", str(self.directory), state["instance_id"]])
        except (psutil.Error, KeyError, TypeError, ValueError, OSError):
            return False

    def observe(self):
        state = _read(self.directory / STATUS)
        owners = _owners()
        known = self._identity(state)
        if (known and owners == {state["pid"]} and
                0 <= time.monotonic() - state.get("stamp", -10) <= 5):
            return {**state, "present": True, "managed": True}
        present = known or bool(owners)
        return dict(present=present, managed=False, ready=False, accepting=False,
                    in_flight=None if present else 0, settings=None, instance_id=None)

    def preflight(self, settings):
        python = self.root / ".venv-basalt/Scripts/python.exe"
        if not all(p.is_file() for p in [python, self.root / "run_qwen4_basalt.py",
                                         self.root / DIST / "bin/basalt.exe",
                                         self.root / DIST / "serve/handler.py",
                                         self.root / DIST / "serve/server.py"]):
            raise RuntimeError("Basalt 启动器、引擎或 Python 环境不完整。")
        _arguments(self.root, settings)
        return python

    def start(self, settings):
        if self.observe()["present"]:
            raise RuntimeError("Basalt 进程仍在运行或端口 8082 已被占用。")
        python = self.preflight(settings)
        self.directory.mkdir(parents=True, exist_ok=True)
        instance = secrets.token_hex(16)
        # This is an instance identifier, never an API key or a control token.
        args = [str(python), "-B", "-u", str(SCRIPT), "--worker", str(self.directory),
                instance, json.dumps(settings, separators=(",", ":"))]
        with (self.directory / "basalt.log").open("wb") as log:
            worker = subprocess.Popen(args, cwd=self.root, stdin=subprocess.DEVNULL,
                                      stdout=log, stderr=subprocess.STDOUT,
                                      creationflags=subprocess.CREATE_NO_WINDOW)
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            if worker.poll() is not None:
                raise RuntimeError("Basalt 加载失败，请检查控制器目录中的 basalt.log。")
            state = self.observe()
            if state["instance_id"] == instance and state["ready"] and not state["accepting"]:
                return
            time.sleep(.3)
        raise RuntimeError("Basalt 加载超时，保持暂停接单。")

    def _send(self, action, timeout=8):
        state = self.observe()
        if not state["managed"]:
            raise RuntimeError("无法确认 Basalt 进程身份或心跳，未执行操作。")
        tag = secrets.token_hex(16)
        deadline = time.monotonic() + timeout
        _write(self.directory / COMMAND, dict(action=action, id=tag, expires=deadline,
                                             instance_id=state["instance_id"]))
        while time.monotonic() < deadline:
            ack = _read(self.directory / STATUS)
            if (ack.get("instance_id") == state["instance_id"] and ack.get("ack") == tag
                    and ack.get("pid") == state["pid"] and ack.get("created") == state["created"]):
                if ack.get("error"):
                    raise RuntimeError(ack["error"])
                return ack
            time.sleep(.08)
        raise RuntimeError("Basalt 未在时限内确认操作，请检查控制器状态。")

    def freeze(self):
        self._send("freeze")

    def probe(self):
        return self._send("probe", 75)["receipt"]

    def admit(self):
        self._send("admit")

    def stop(self):
        ack = self._send("stop")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if not self._identity(ack) and not _owners():
                final = _read(self.directory / STATUS)
                if final.get("ack") == ack["ack"] and final.get("clean_exit") is True:
                    return
                raise RuntimeError("Basalt 进程已退出但缺少正常关闭回执，已停止切换。")
            time.sleep(.2)
        raise RuntimeError("Basalt 未正常退出，已停止切换，未强制终止进程。")


class _Gate:
    def __init__(self):
        self.lock = threading.RLock()
        self.router = None
        self.accepting = self.stopping = False
        self.active = 0
        self.receipt = None
        self.probe_header = secrets.token_hex(32).encode()

    def handler(self, base, blocked):
        gate = self

        class GatedHandler(base):
            def parse_request(self):
                if not super().parse_request():
                    return False
                # Only the worker knows this ephemeral value. Basalt itself
                # still checks its configured API key on the probe request.
                path = self.path.split("?")[0].rstrip("/")
                private = (self.client_address[0] == "127.0.0.1" and
                           path in ("/props", "/v1/chat/completions") and
                           secrets.compare_digest(self.headers.get("X-Mode-Probe", "").encode(),
                                                  gate.probe_header))
                with gate.lock:
                    if (not gate.stopping and (gate.accepting or private) and
                            not (self.command == "POST" and path in blocked)):
                        gate.active += 1
                        self.counted = True
                        return True
                self.close_connection = True
                self._json(503, {"error": {"message": "Node not accepting requests"}},
                           {"Retry-After": "5", "Cache-Control": "no-store"})
                return False

            def handle_one_request(self):
                self.counted = False
                try:
                    super().handle_one_request()
                finally:
                    if self.counted:
                        with gate.lock:
                            gate.active -= 1

        return GatedHandler

    def sample(self):
        """Take the maximum, not the sum, of overlapping HTTP and engine work."""
        with self.lock:
            router = self.router
            if not router or router.registering or len(router.services) != 1:
                return False, None
            svc = router.services[0]
            ready = (not self.stopping and not router.stopping and not svc.loading and
                     not svc.booting and svc.loaded() and not svc.external_sleep)
            if not ready:
                self.accepting = False
                self.receipt = None
            slots = svc.slot_stats()
            with router.cv:
                count = max(self.active, router.running + len(router.queue),
                            slots["active"] + slots["queue_depth"])
            return ready, count

    def request(self, path, body=None):
        if _owners() != {os.getpid()}:
            raise RuntimeError("推理端口归属不明。")
        headers = {"Content-Type": "application/json", "X-Mode-Probe": self.probe_header}
        if self.router.shared.api_key:
            headers["Authorization"] = ("Bearer " + self.router.shared.api_key).encode()
        with closing(http.client.HTTPConnection("127.0.0.1", PORT, timeout=30)) as conn:
            conn.request("POST" if body else "GET", path, json.dumps(body) if body else None, headers)
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError("Basalt 探测失败。")
            return json.loads(response.read())

    def probe(self, settings):
        props = self.request("/props")
        actual = props["default_generation_settings"]
        if (actual["n_ctx"] != settings["context"] or
                abs(actual["params"]["temperature"] - settings["temperature"]) > .0001 or
                Path(props["model_path"]).name != MODELS[settings["variant"]]):
            raise RuntimeError("Basalt 实际加载配置与所选配置不符。")
        started = time.monotonic()
        reply = self.request("/v1/chat/completions", {
            "model": "qwen4-35b-a3b", "messages": [{"role": "user", "content": "Reply only OK."}],
            "stream": False, "max_tokens": 12, "temperature": 0, "enable_thinking": False,
        })
        choice, tokens = reply["choices"][0], reply["usage"]["completion_tokens"]
        if (choice["finish_reason"] not in ("stop", "length") or
                not choice["message"]["content"].strip() or tokens < 1):
            raise RuntimeError("Basalt 没有生成有效文本。")
        return dict(request_id=reply["id"], completion_tokens=tokens,
                    elapsed_ms=round((time.monotonic() - started) * 1000))

    def apply(self, action, settings):
        with self.lock:
            ready, count = self.sample()
            if action == "freeze":
                self.accepting = False
                return
            if action == "admit" and ready and self.receipt:
                self.accepting = True
                return
            if action == "stop" and not self.accepting and count == 0 and not self.router.front.loading:
                self.stopping = True
                return
            if action != "probe" or not ready:
                raise RuntimeError("Basalt 未完成排空或推理验证，已拒绝操作。")
            if not self.accepting:
                self.receipt = None  # A failed recheck must not reuse a previous success.
        # Do not hold the gate across a self-request.
        self.receipt = self.probe(settings)

    def monitor(self, directory, instance, settings):
        state = dict(instance_id=instance, settings=settings, pid=os.getpid(),
                     created=psutil.Process().create_time(), ack=None)
        previous = None
        published = 0
        while True:
            cmd = _read(directory / COMMAND)
            if (cmd.get("instance_id") == instance and cmd.get("id") != state["ack"] and
                    time.monotonic() < cmd.get("expires", 0)):
                state.update(ack=cmd["id"], error=None)
                try:
                    self.apply(cmd["action"], settings)
                except RuntimeError as exc:
                    state["error"] = str(exc)
                except Exception:
                    state["error"] = "Basalt 探测失败，请检查运行配置及日志。"
            ready, count = self.sample()
            state.update(ready=ready, in_flight=count, accepting=self.accepting, receipt=self.receipt)
            now = time.monotonic()
            if previous != state or now - published >= 1:
                try:
                    _write(directory / STATUS, dict(state, stamp=now))
                except OSError:
                    with self.lock:
                        self.accepting = False
                else:
                    previous, published = state.copy(), now
                    if self.stopping:
                        _thread.interrupt_main()  # Basalt's own Ctrl+C handler sends QUIT to its engine.
                        return
            time.sleep(.1)


def _worker(directory, instance, settings):
    root = SCRIPT.parents[2]
    sys.path.insert(0, str(root / DIST))
    from serve import server, handler  # load this exact distribution before running the launcher

    gate = _Gate()
    factory = handler.make_handler

    def gated(router):
        gate.router = router
        return gate.handler(factory(router), handler.OWN_PAGE_ROUTES)

    if server.serve is not handler.serve:
        raise RuntimeError("Basalt HTTP 接口版本不匹配。")
    handler.make_handler = gated
    threading.Thread(target=gate.monitor, args=(directory, instance, settings), daemon=True).start()
    launcher = root / "run_qwen4_basalt.py"
    sys.argv = [str(launcher), *_arguments(root, settings)]
    try:
        runpy.run_path(str(launcher), run_name="__main__")
    except SystemExit as exc:
        # run_qwen4_basalt.py exits with the code returned by server.main().
        # A vanished listener alone cannot prove that shutdown completed.
        if gate.stopping and exc.code == 0:
            state = _read(directory / STATUS)
            if state.get("instance_id") == instance:
                _write(directory / STATUS, dict(state, clean_exit=True))
        raise


if __name__ == "__main__" and len(sys.argv) == 5 and sys.argv[1] == "--worker":
    _worker(Path(sys.argv[2]), sys.argv[3], json.loads(sys.argv[4]))
