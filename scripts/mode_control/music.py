"""ACE worker adapter. Only the controller can issue lifecycle commands."""

import json
import ntpath
import os
import re
import secrets
import subprocess
import time
from contextlib import contextmanager
from http.client import HTTPConnection

import psutil

from .h3 import read_json


def desktop_paths(config):
    """Additional WDDM desktop exceptions are local, exact executable paths."""
    if not config.exists():
        return frozenset()
    paths = read_json(config).get("desktop_paths")
    if not isinstance(paths, list) or not all(
        isinstance(p, str) and re.fullmatch(r"[A-Za-z]:[\\/][^:*?<>|\x00]+\.exe", p, re.IGNORECASE)
        and ".." not in p.replace("/", "\\").split("\\") for p in paths
    ):
        raise RuntimeError("音乐 GPU 本机配置无效，请核对 desktop_paths。")
    return frozenset(ntpath.normcase(p) for p in paths)


def check_music_gpu_processes(processes, allowed_paths=frozenset()):
    if (processes is None or processes.tag != "processes" or (processes.text or "").strip()
            or any(p.tag != "process_info" for p in processes)):
        raise RuntimeError("无法读取 GPU 进程列表，未启动音乐。")
    desktop = {"applicationframehost", "armourycrate", "awcc", "chatgpt",
               "codex-computer-use-swift", "crossdeviceresume", "deepseek harness",
               "explorer", "msedgewebview2", "phoneexperiencehost", "promecefpluginhost",
               "searchhost", "shellexperiencehost", "shellhost", "startmenuexperiencehost",
               "textinputhost", "video.ui", "wallpaper64", "windowsterminal", "chrome", "msedge"}
    blocked = 0
    for proc in processes.findall("process_info"):
        kind = proc.findtext("type") or "?"
        path = proc.findtext("process_name") or ""
        name = ntpath.basename(path).casefold().removesuffix(".exe")
        known = name in desktop or ntpath.normcase(path) in allowed_paths
        if kind not in {"G", "C+G"} or not known or not (proc.findtext("pid") or "").isdecimal():
            blocked += 1
    if blocked:
        raise RuntimeError(f"GPU 有 {blocked} 个计算或未识别进程，未启动音乐。")


class Music:
    def __init__(self, root, state_dir):
        self.gpu_config = root / ".music-gpu.local.json"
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
        desktop_paths(self.gpu_config)
        models = (self.base / "models").resolve()
        if not all(
            p.is_file()
            for p in (self.python, self.script, self.script.with_name("node_profile.py"),
                      self.script.with_name("timing.py"), models / "verified.json")
        ):
            raise RuntimeError("ACE 环境或模型尚未完成校验。")
        files = read_json(models / "verified.json")
        if not {"lm/model.safetensors", "dit/weights.safetensors", "decoder/weights.safetensors"} <= files.keys():
            raise RuntimeError("模型清单不完整。")
        for path, size in files.items():
            item = (models / path).resolve()
            if not item.is_relative_to(models) or type(size) is not int or size <= 0:
                raise RuntimeError("模型清单无效。")
            if not item.is_file() or item.stat().st_size != size:
                raise RuntimeError("模型文件大小已变化，请重新核验。")
        for p in psutil.process_iter(["name", "cmdline"]):
            if (p.info["name"] or "").lower() in ("python.exe", "pythonw.exe") and any(
                ntpath.basename(arg).casefold() in ("run_film.py", "h3_pipeline.py")
                for arg in p.info["cmdline"] or []
            ):
                raise RuntimeError("影片批次尚未结束，暂不启动音乐。")
        if any((self.base.parent / "AI-movie/output/.h3_scheduler").glob("*.ticket")):
            raise RuntimeError("视频票据仍在使用。")
        # Verify the log is writable before the controller drains the old model.
        try:
            (self.base / "logs").mkdir(exist_ok=True)
            with (self.base / "logs/service.log").open("ab"):
                pass
        except OSError:
            raise RuntimeError("无法创建或写入音乐服务日志，请检查本机安装。") from None

    def _owner(self):
        """Distinguish an absent worker from an occupied but unverified port."""
        record = read_json(self.record)
        listeners = [c for c in psutil.net_connections("tcp")
                     if c.status == psutil.CONN_LISTEN and c.laddr.port == 23765]
        pid = record.get("pid")
        if type(pid) is not int or pid <= 0:
            return bool(listeners), None
        try:
            proc = psutil.Process(pid)
            if proc.create_time() != record.get("born") or proc.cmdline()[-1:] != [str(self.script)]:
                return bool(listeners), None
        except psutil.NoSuchProcess:
            return bool(listeners), None
        except (psutil.Error, OSError, ValueError, OverflowError):
            return True, None
        if (len(listeners) != 1 or listeners[0].pid != pid or listeners[0].laddr.ip != "127.0.0.1"
                or not isinstance(record.get("secret"), str)
                or not re.fullmatch("[0-9a-f]{64}", record["secret"])):
            return True, None
        return True, record

    @staticmethod
    def _validate_status(status, pid):
        if (not isinstance(status, dict) or status.get("node") != "living"
                or type(status.get("pid")) is not int or status["pid"] != pid
                or type(status.get("ready")) is not bool or type(status.get("accepting")) is not bool
                or (status["accepting"] and not status["ready"])
                or type(status.get("running")) is not int or not 0 <= status["running"] <= 1
                or type(status.get("queued")) is not int or status["queued"] < 0):
            raise RuntimeError("无法核对音乐节点身份或队列状态。")
        return status

    def _command(self, action, owner):
        from http.client import HTTPException

        conn = HTTPConnection("127.0.0.1", 23765, timeout=3)
        try:
            # Connect first, then verify ownership before sending credentials.
            conn.connect()
            if owner is None or self._owner()[1] != owner:
                raise RuntimeError("音乐进程已变化，未发送控制指令。")
            conn.request(
                "POST",
                "/control/" + action,
                b"",
                {"Authorization": owner["secret"]},
            )
            r = conn.getresponse()
            if r.status != 200:
                raise RuntimeError("音乐服务拒绝操作，请检查队列。")
            return self._validate_status(json.loads(r.read()), owner["pid"])
        except HTTPException:
            raise RuntimeError("音乐服务未返回有效回执。") from None
        finally:
            conn.close()

    def call(self, action):
        _, owner = self._owner()
        if owner is None:
            raise RuntimeError("无法确认本机音乐服务归属。")
        status = self._command("status", owner)
        if action == "status":
            return status
        if action == "stop" and (status["accepting"] or status["running"] or status["queued"]):
            raise RuntimeError("音乐仍在接单或有待完成任务。")
        return self._command(action, owner)

    def forward(self, method, route, handler):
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
            # A POST body can outlive the listener checked by the HTTP handler.
            conn.connect()
            _, owner = self._owner()
            if owner is None:
                raise RuntimeError("无法确认本机音乐服务归属。")
            conn.request(method, route, body, {"X-Music": "1"})
            response = conn.getresponse()
            if response.status != 200:
                return 409, {"error": "音乐请求被拒绝，请核对模式、参数及队列。"}
            if route.startswith("/audio/"):
                return 200, response.read()
            data = json.loads(response.read())
            if route == "/status":
                self._validate_status(data, owner["pid"])
            if method == "GET" and route == "/jobs":
                data = [
                    {k: j[k] for k in ("id", "title", "seconds", "status", "use_score", "phase") if k in j}
                    for j in data
                ]
            return 200, data
        finally:
            conn.close()

    def observe(self):
        present, owner = self._owner()
        result = {
            "present": present,
            "managed": False,
            "ready": False,
            "accepting": False,
            "in_flight": None,
        }
        if owner is not None:
            try:
                s = self._command("status", owner)
            except (OSError, ValueError, RuntimeError):
                return result
            result.update(managed=True, ready=s["ready"], accepting=s["accepting"],
                          in_flight=s["queued"] + s["running"], music=s)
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
        check_music_gpu_processes(processes, desktop_paths(self.gpu_config))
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
            AI_MUSIC_NODE="living",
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
