"""Windows adapter for the local, loopback-only H3 installation."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

import psutil


WORKER = Path(__file__).resolve().with_name("h3_worker.py")
SERVER = "http://127.0.0.1:8192"
PORTS = {8190, 8191, 8192}
PRESET = "h3-t2v-short"
DEMO = ("A small red paper boat drifts along a sunlit stream. Ripples spread "
        "from the bow, warm reflections flicker on the water. Continuous close "
        "tracking shot, natural sound of flowing water, no voices or titles.")


def read_json(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(value, dict):
            return value
    except (ValueError, OSError):
        pass
    return {}


def write_json(path, value):
    temp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
    try:
        temp.write_text(json.dumps(value), encoding="utf-8")
        for retry in range(6):
            try:
                os.replace(temp, path)
                return
            except PermissionError:  # Windows reader briefly owns the old handle.
                if retry == 5:
                    raise
                time.sleep(0.015)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def _startup_lock(project):
    # Same byte as AI-movie/start_h3_runtime.ps1 and h3_scheduler.startup_lock.
    import msvcrt
    lock = project / "output/.h3_scheduler/startup.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise RuntimeError("另一个 H3 启动器正在运行，请稍后重试。") from None
        yield


def _listeners():
    return {(c.laddr.port, c.pid, c.laddr.ip) for c in psutil.net_connections("tcp")
            if c.status == psutil.CONN_LISTEN and c.laddr.port in PORTS}


def _owns_worker(info, state):
    try:
        proc = psutil.Process(info["pid"])
        return (proc.create_time() == info["born"] and
                proc.cmdline()[-3:] == [str(WORKER), "serve", str(state)])
    except (psutil.Error, KeyError, TypeError, ValueError, OSError):
        return False


class ManagedComfy:
    """Shared IPC for the two independent, loopback-only ComfyUI instances."""

    def _inspect(self):
        info = read_json(self.status)
        sockets = self._sockets()
        ours = self._owns(info)
        present = ours or bool(sockets)
        managed = ours and (not sockets or sockets == {(self.port, info["pid"], "127.0.0.1")})
        ready = (managed and bool(sockets) and info.get("ready") is True
                 and 0 <= time.time() - info.get("updated", 0) <= 8)
        observed = dict(present=present, managed=managed, ready=ready,
                        accepting=ready and info.get("accepting") is True,
                        in_flight=info.get("in_flight") if ready else (None if present else 0))
        return observed, info

    def observe(self):
        return self._inspect()[0]

    def _change(self, action):
        current, worker = self._inspect()
        if not current["ready"]:
            raise RuntimeError("无法确认 H3 受管实例或心跳，未发送指令。")
        if action == "stop" and (current["accepting"] or current["in_flight"] != 0):
            raise RuntimeError("H3 尚未停止接单或仍有任务。")
        request_id = uuid.uuid4().hex
        write_json(self.command, dict(session=worker["session"], action=action, id=request_id,
                                      expires=time.time() + 6))
        deadline = time.monotonic() + 9
        while time.monotonic() < deadline:
            report = read_json(self.status)
            if report.get("session") == worker["session"] and report.get("ack") == request_id:
                if report.get("ok") is not True:
                    raise RuntimeError("H3 拒绝切换，请核实提交、排队和在途任务。")
                return worker
            time.sleep(0.1)
        raise RuntimeError("H3 未确认指令，保留现有进程。")

    def freeze(self):
        self._change("freeze")

    def admit(self):
        self._change("admit")

    def stop(self):
        worker = self._change("stop")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if not self._owns(worker) and not self._sockets():
                final = read_json(self.status)
                if final.get("session") == worker["session"] and final.get("clean_exit") is True:
                    return
                raise RuntimeError("H3 已退出但缺少正常关闭回执，未启动下一负载。")
            time.sleep(0.25)
        raise RuntimeError("未确认 H3 正常退出和端口释放，禁止加载下一模型。")


class H3(ManagedComfy):
    port = 8192

    def __init__(self, root: Path, state_dir: Path):
        self.project = Path(root).resolve().parent / "AI-movie"
        self.deploy = self.project / "h3-tensorfold-deploy"
        self.python = self.deploy / "tensorfold-h3/.venv/Scripts/python.exe"
        self.state = Path(state_dir).resolve()
        self.status = self.state / "h3-status.json"
        self.command = self.state / "h3-command.json"

    def _sockets(self):
        return _listeners()

    def _owns(self, info):
        return _owns_worker(info, self.state)

    def _environment(self):
        env = os.environ.copy()
        for key in ("BONSAI_API_KEY", "PYTHONHOME", "PYTHONPATH"):
            env.pop(key, None)
        env.update(PYTHONIOENCODING="utf-8", PYTHONPATH=str(self.deploy / "addons/facerefine/python313"),
                   TFVIDEO_REPO=str(self.deploy / "tensorfold-h3"), TFVIDEO_CACHE=str(self.deploy / "cache/engines"),
                   TRITON_CACHE_DIR=str(self.deploy / "cache/triton"), TORCHINDUCTOR_CACHE_DIR=str(self.deploy / "cache/inductor"),
                   TORCH_EXTENSIONS_DIR=str(self.deploy / "tensorfold-h3/.build/torch_ext"), TFVIDEO_TIME_NODES="1",
                   TFVIDEO_LOW_RAM="1", TFVIDEO_PIN_HOST="0", TFVIDEO_PIN_STAGING="1", HF_HUB_DISABLE_TELEMETRY="1",
                   MAX_JOBS="2", DO_NOT_TRACK="1", TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL="1")
        env.setdefault("TFVIDEO_ACTIVATION_RESERVE_GIB", "7.5")
        env.setdefault("CUDA_VISIBLE_DEVICES", "0")
        return env

    def preflight(self):
        config = read_json(self.project / "integrations/h3_runtime.json")
        if config.get("default_server") != SERVER or config.get("launcher") != "start_story_film.bat":
            raise RuntimeError("H3 运行配置与本机受管服务不匹配。")
        for required in (self.python, self.deploy / "ComfyUI/main.py", self.deploy / "extra_model_paths.yaml",
                         self.deploy / "facerefine_paths.yaml", self.project / "h3_scheduler.py", WORKER):
            if not required.is_file():
                raise RuntimeError("缺少 H3 组件，请检查 AI-movie 安装。")

    def start(self):
        self.preflight()
        self.state.mkdir(parents=True, exist_ok=True)
        with _startup_lock(self.project):
            if self.observe()["present"]:
                raise RuntimeError("已有 H3 服务或 8190–8192 端口被占用，取消启动。")
            with (self.state / "h3-runtime.log").open("ab") as log:
                proc = subprocess.Popen([self.python, "-B", "-s", WORKER, "serve", self.state],
                                        cwd=self.deploy, env=self._environment(), stdin=subprocess.DEVNULL,
                                        stdout=log, stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError("H3 启动失败，请查看本机 h3-runtime.log。")
                if self.observe()["accepting"]:
                    return
                time.sleep(0.5)
            raise RuntimeError("H3 启动超时，保留进程，等待人工核实。")

    def _prompt(self, workflow_ref, inputs_ref):
        if workflow_ref != PRESET:
            raise ValueError("仅支持 h3-t2v-short 本机工作流。")
        if inputs_ref == "demo":
            return DEMO
        if not isinstance(inputs_ref, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", inputs_ref):
            raise ValueError("无效的 H3 输入引用。")
        folder = self.state / "h3-inputs"
        path = folder / (inputs_ref + ".json")
        if (path.resolve() != path or not path.is_file() or path.stat().st_size > 32768):
            raise ValueError("未找到受信任的本机 H3 输入。")
        item = read_json(path)
        prompt = item.get("prompt")
        if set(item) != {"prompt"} or not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 4000:
            raise ValueError("H3 输入文件只能包含 1–4000 字的 prompt。")
        return prompt.strip()

    def validate(self, workflow_ref, inputs_ref):
        self._prompt(workflow_ref, inputs_ref)

    def run_video(self, job_id, workflow_ref, inputs_ref):
        prompt = self._prompt(workflow_ref, inputs_ref)
        if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", job_id):
            raise ValueError("无效的 H3 任务编号。")
        if not self.observe()["accepting"]:
            raise RuntimeError("受管 H3 服务未接单。")
        # The H3 environment already includes the existing FIFO's dependencies.
        # No timeout kills this client or loses its submission receipt.
        task = self.state / "h3-jobs" / job_id
        task.mkdir(parents=True, exist_ok=True)
        with (task / "client.log").open("ab") as log:
            result = subprocess.run([self.python, "-B", "-s", WORKER, "submit", self.state, job_id],
                                    input=prompt.encode("utf-8"), stdout=log, stderr=subprocess.STDOUT,
                                    env=self._environment(), cwd=self.deploy, creationflags=subprocess.CREATE_NO_WINDOW)
        saved = read_json(task / "result.json")
        if result.returncode or not saved.get("receipt") or not saved.get("artifact_ref"):
            raise RuntimeError("H3 未确认成片，保留提交记录，请检查本机任务目录。")
        return {"receipt": saved["receipt"], "artifact_ref": saved["artifact_ref"]}
