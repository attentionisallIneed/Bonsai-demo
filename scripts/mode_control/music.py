"""ACE worker adapter. Only the controller can issue lifecycle commands."""

from contextlib import contextmanager
from http.client import HTTPConnection
import json
import os
import secrets
import subprocess
import time

import psutil
from .h3 import read_json


class Music:
    def __init__(self, root, state_dir):
        self.base = root.parent / "AI-Music"
        self.python = self.base / "upstream/.venv/Scripts/python.exe"
        self.script = self.base / "src/service.py"
        self.record = state_dir / "music.json"

    @contextmanager
    def video_guard(self):
        import msvcrt

        folder = self.base.parent / "AI-movie/output/.h3_scheduler"
        folder.mkdir(exist_ok=True, parents=True)
        with (folder / "queue.lock").open("a+b") as f:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            if any(folder.glob("*.ticket")):
                raise RuntimeError("AI-movie 有在途或待核实的调度票据。")
            yield

    def preflight(self):
        if not all(
            p.is_file()
            for p in [self.python, self.script, self.base / "models/verified.json"]
        ):
            raise RuntimeError("ACE 环境或模型尚未完成校验。")
        files = read_json(self.base / "models/verified.json")
        if not {"lm/model.safetensors", "dit/weights.safetensors", "decoder/weights.safetensors"} <= files.keys():
            raise RuntimeError("模型清单不完整。")
        for path, size in files.items():
            if (self.base / "models" / path).stat().st_size != size:
                raise RuntimeError("模型文件大小已变化，请重新核验。")
        for p in psutil.process_iter(["name", "cmdline"]):
            if (p.info["name"] or "").lower() in ("python.exe", "pythonw.exe") and any(
                arg.replace(chr(92), "/").endswith(("/run_film.py", "/h3_pipeline.py"))
                for arg in p.info["cmdline"] or []
            ):
                raise RuntimeError("影片批次尚未结束，暂不启动音乐。")
        if any((self.base.parent / "AI-movie/output/.h3_scheduler").glob("*.ticket")):
            raise RuntimeError("视频票据仍在使用。")

    def call(self, action):
        conn = HTTPConnection("127.0.0.1", 23765, timeout=3)
        try:
            conn.request(
                "POST",
                "/control/" + action,
                b"",
                {"Authorization": read_json(self.record)["secret"]},
            )
            r = conn.getresponse()
            if r.status != 200:
                raise RuntimeError("音乐服务拒绝操作，请检查队列。")
            return json.loads(r.read())
        finally:
            conn.close()

    def forward(self, method, route, handler):
        import re

        body = None
        if method == "POST" and route in ("/jobs", "/cancel"):
            size = int(handler.headers.get("Content-Length", "0"))
            if not 0 < size <= 65536 or handler.headers.get("Transfer-Encoding"):
                return 400, {}
            body = handler.rfile.read(size)
        elif method != "GET" or not re.fullmatch(
            r"/(status|jobs|(?:audio|lyrics)/[a-f0-9]{32})", route
        ):
            return 404, {}
        conn = HTTPConnection("127.0.0.1", 23765, timeout=15)
        try:
            conn.request(method, route, body, {"X-Music": "1"})
            response = conn.getresponse()
            if response.status != 200:
                return 409, {"error": "音乐请求被拒绝，请核对模式、参数及队列。"}
            if route.startswith("/audio/"):
                return 200, response.read()
            data = json.loads(response.read())
            if method == "GET" and route == "/jobs":
                data = [
                    {k: j[k] for k in ("id", "title", "seconds", "status", "use_score", "phase") if k in j}
                    for j in data
                ]
            return 200, data
        finally:
            conn.close()

    def observe(self):
        r = read_json(self.record)
        listeners = [
            c
            for c in psutil.net_connections("tcp")
            if c.status == "LISTEN" and c.laddr.port == 23765
        ]
        result = dict(
            present=bool(listeners),
            managed=False,
            ready=False,
            accepting=False,
            in_flight=None,
        )
        try:
            p = psutil.Process(r["pid"])
            if p.create_time() != r["born"] or str(self.script) not in p.cmdline():
                return result
            result["present"] = True
            if listeners and (len(listeners) != 1 or listeners[0].pid != p.pid):
                return result
            result["managed"] = True
            if listeners:
                s = self.call("status")
                if s["pid"] == p.pid:
                    result.update(
                        ready=s["ready"],
                        accepting=s["accepting"],
                        in_flight=s["queued"] + s["running"],
                        music=s,
                    )
        except (KeyError, psutil.NoSuchProcess, OSError, ValueError, RuntimeError):
            pass
        return result

    def start(self):
        self.preflight()
        if self.observe()["present"]:
            raise RuntimeError("音乐进程或端口已存在。")
        # WDDM includes ordinary desktop compositors in --query-compute-apps.
        from xml.etree import ElementTree
        report = subprocess.check_output(
            ["nvidia-smi", "-q", "-x", "-i", "0"],
            creationflags=0x08000000,
            timeout=6,
        )
        processes = ElementTree.fromstring(report).find("gpu/processes")
        desktop = {"applicationframehost", "armourycrate", "awcc", "chatgpt",
                   "codex-computer-use-swift", "crossdeviceresume", "deepseek harness",
                   "explorer", "msedgewebview2", "phoneexperiencehost", "promecefpluginhost",
                   "searchhost", "shellexperiencehost", "shellhost", "startmenuexperiencehost",
                   "textinputhost", "video.ui", "wallpaper64", "windowsterminal", "chrome", "msedge"}
        if processes is None or any(
            p.findtext("type") not in {"G", "C+G"} or
            os.path.basename(p.findtext("process_name", "")).lower().removesuffix(".exe") not in desktop
            for p in processes.findall("process_info")
        ):
            raise RuntimeError("仍有 GPU 计算进程，未启动音乐。")
        secret = secrets.token_hex(32)
        env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in (
                "PYTHONHOME",
                "PYTHONPATH",
                "BONSAI_API_KEY",
                "HF_TOKEN",
                "OPENAI_API_KEY",
            )
        }
        env.update(
            PYTHONUTF8="1",
            HF_HUB_DISABLE_TELEMETRY="1",
            VLLM_NO_USAGE_STATS="1",
            HF_HUB_OFFLINE="1",
            TRANSFORMERS_OFFLINE="1",
            DO_NOT_TRACK="1",
            HTTP_PROXY="http://127.0.0.1:1",
            HTTPS_PROXY="http://127.0.0.1:1",
            NO_PROXY="localhost,127.0.0.1",
        )
        with (self.base / "logs/service.log").open("ab") as log:
            proc = subprocess.Popen(
                [str(self.python), "-u", str(self.script)],
                cwd=self.base,
                stdin=subprocess.PIPE,
                stdout=log,
                stderr=log,
                creationflags=0x08000000,
                env=env,
            )
        # Windows venv launcher creates the actual Python process. Worker writes
        # its own PID and creation time before importing any CUDA modules.
        proc.stdin.write((secret + "\n").encode())
        proc.stdin.close()
        deadline = time.monotonic() + 780
        while proc.poll() is None and time.monotonic() < deadline:
            if (
                read_json(self.record).get("secret") == secret
                and self.observe()["ready"]
            ):
                self.admit()
                return
            time.sleep(0.6)
        raise RuntimeError("ACE 加载未通过，请查看 AI-Music/logs/service.log。")

    def freeze(self):
        self.call("freeze")

    def admit(self):
        self.call("admit")

    def stop(self):
        self.call("stop")
        for _ in range(160):
            if not self.observe()["present"]:
                return
            time.sleep(0.5)
        raise RuntimeError("未确认音乐服务退出。")
