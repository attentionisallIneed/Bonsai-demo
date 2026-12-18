"""Control Imagen's dedicated Windows ComfyUI without replacing its installation."""
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import subprocess
import time

import psutil

if __package__:
    from .h3 import ManagedComfy, PORTS, read_json
else:  # image_worker.py under Imagen's Python
    from h3 import ManagedComfy, PORTS, read_json


PORT = 8189
WORKER = Path(__file__).resolve().with_name("image_worker.py")
MODELS = ("diffusion_models/minimax_h3_image_pruned_w4a8.safetensors",
          "text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
          "vae/minimax_h3_image_vae_fp16.safetensors")


def comfy_args(project):
    # Imagen's status probe checks both complete paths in the native command line.
    runtime = project / ".runtime"
    return [str(runtime / "ComfyUI/main.py"), "--base-directory", str(runtime),
            "--listen", "127.0.0.1", "--port", str(PORT), "--disable-auto-launch",
            "--disable-all-custom-nodes", "--disable-api-nodes", "--disable-pinned-memory",
            "--extra-model-paths-config", str(project / "inference/h3_nodes.yaml"),
            "--whitelist-custom-nodes", "imagen_h3_cooling", "--preview-method", "none"]


@contextmanager
def control_lock(runtime):
    """Serialize with the first-byte FileLock in Imagen/inference/comfy_control.py."""
    import msvcrt
    deadline = time.monotonic() + 4
    with (runtime / "control.lock").open("a+b") as handle:
        while True:
            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise RuntimeError("Imagen 正在处理另一项服务操作，请稍后重试。") from None
                time.sleep(.1)
        yield  # Closing the handle also releases its lock on process exit.


def _listeners(ports):
    return {(c.laddr.port, c.pid, c.laddr.ip) for c in psutil.net_connections("tcp")
            if c.status == psutil.CONN_LISTEN and c.laddr.port in ports}


def _queue_available():
    connection = HTTPConnection("127.0.0.1", PORT, timeout=2)
    try:
        connection.request("GET", "/queue")
        response = connection.getresponse()
        if response.status != 200:
            return False
        queue = json.load(response)
        return isinstance(queue, dict) and all(isinstance(queue.get(k), list)
                                               for k in ("queue_running", "queue_pending"))
    except (HTTPException, OSError, ValueError):
        return False
    finally:
        connection.close()


class Image(ManagedComfy):
    port = PORT

    def __init__(self, root: Path, state_dir: Path):
        self.project = Path(root).resolve().parent / "imagen"
        self.runtime = self.project / ".runtime"
        self.python = self.runtime / "venv/Scripts/python.exe"
        self.state = Path(state_dir).resolve()
        self.status = self.state / "image-status.json"
        self.command = self.state / "image-command.json"
        self.argv = [str(WORKER), str(self.state), *comfy_args(self.project)]

    def _sockets(self):
        return _listeners({PORT})

    def _owns(self, info):
        try:
            proc = psutil.Process(info["pid"])
            return (proc.create_time() == info["born"] and
                    proc.cmdline()[-len(self.argv):] == self.argv)
        except (psutil.Error, KeyError, TypeError, ValueError, OSError):
            return False

    def preflight(self):
        plugin = self.project / "inference/comfy_nodes/imagen_h3_cooling"
        dependencies = (self.python, WORKER, self.runtime / "ComfyUI/main.py",
                        self.project / "inference/h3_nodes.yaml",
                        plugin / "__init__.py", plugin / "cooling.py", plugin / "windows.py")
        if not all(p.is_file() for p in dependencies):
            raise RuntimeError("缺少 Imagen 运行环境或 H3 温控扩展，取消切换。")
        for model in MODELS:
            weights = self.runtime / "models" / model
            if not weights.is_file() or not weights.stat().st_size:
                raise RuntimeError("缺少 Imagen 的 H3 图像模型、文本编码器或 VAE。")
        if read_json(plugin / "settings.json").get("enabled") is not True:
            raise RuntimeError("未确认 H3 温控已启用，取消切换。")

    def start(self):
        self.preflight()
        self.state.mkdir(parents=True, exist_ok=True)
        with control_lock(self.runtime):
            if self.observe()["present"] or _listeners(PORTS | {8082}):
                raise RuntimeError("已有推理、图片或视频服务占用本机端口，取消启动。")
            # The default directory must exist even with a whitelist.
            (self.runtime / "custom_nodes").mkdir(exist_ok=True)
            env = os.environ.copy()
            for key in ("BONSAI_API_KEY", "PYTHONHOME", "PYTHONPATH"):
                env.pop(key, None)
            env.update(PYTHONIOENCODING="utf-8", HF_HUB_DISABLE_TELEMETRY="1", DO_NOT_TRACK="1",
                       CUDA_VISIBLE_DEVICES="0", TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL="1")
            with (self.state / "image-runtime.log").open("ab") as log:
                proc = subprocess.Popen([self.python, "-u", "-s", "-B", *self.argv],
                                        cwd=self.runtime / "ComfyUI", env=env, stdin=subprocess.DEVNULL,
                                        stdout=log, stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError("Imagen 启动失败，请查看本机 image-runtime.log。")
                if self.observe()["accepting"] and _queue_available():
                    return
                time.sleep(.5)
            raise RuntimeError("未确认 Imagen 就绪，保留进程并暂停切换。")

    def stop(self):
        with control_lock(self.runtime):
            super().stop()
