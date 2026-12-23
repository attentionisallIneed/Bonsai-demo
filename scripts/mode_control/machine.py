"""Windows dependencies of the mode controller. No remote shell or gateway mutations."""
import json
import os
import subprocess
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request

import psutil

PRIMARY, BACKUP, AUTO = "qwen4-5070ti", "qwen4-3060", "qwen4-auto"
GATEWAY = "https://llm.fate-gpt.com"
CREATE_HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class ServiceUnavailable(RuntimeError):
    """An offline node / unavailable upstream, distinct from invalid proof or auth."""


def read_config(root):
    file = root / ".bonsai-server.local.json"
    return json.loads(file.read_text(encoding="utf-8-sig")) if file.exists() else {}


def load_preset(root):
    selection = root / ".cache/desktop-launcher/qwen4-model.txt"
    saved = selection.read_text(encoding="utf-8-sig").strip() if selection.is_file() else ""
    return dict(variant="Uncensored" if "Uncensored" in saved else "Original",
                context=131072, budget=-1, temperature=1.0)


class Machine:
    def __init__(self, root, state_dir):
        from .basalt import Basalt
        from .h3 import H3
        from .image import Image
        self.root, self.state_dir = root, state_dir
        self.ai, self.h3 = Basalt(root, state_dir), H3(root, state_dir)
        from .music import Music
        self.music = Music(root, state_dir)
        self.image = Image(root, state_dir)
        self.default = load_preset(root)
        self.http = build_opener(ProxyHandler({}), NoRedirect())
        self.caddy = root / "bin/qwen4-chat/caddy.exe"
        self.frp = root / "frp/frpc.exe"

    def vram(self):
        cmd = [str(Path(os.environ["SystemRoot"]) / "System32/nvidia-smi.exe"),
               "--id=0", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"]
        try:
            values = subprocess.check_output(cmd, timeout=5, stderr=subprocess.DEVNULL,
                                             creationflags=CREATE_HIDDEN, text=True)
            used, total = map(int, values.strip().split(","))
            if 0 <= used <= total:
                return used, total
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        return None, None

    def check_free(self, wait=25):
        # Allow desktop/DWM usage, but never infer successful release solely from a closed port.
        deadline = time.monotonic() + wait
        while True:
            used, total = self.vram()
            if used is not None and total - used >= 12288 and used <= 4096:
                return used
            if time.monotonic() >= deadline:
                raise RuntimeError("显存释放无法确认（需至少 12 GiB 可用），未启动新负载。")
            time.sleep(0.7)

    def _get(self, url, payload=None, timeout=8, rid=None):
        cfg = read_config(self.root)
        key = (os.getenv("BONSAI_API_KEY") or cfg.get("ApiKey") or "").strip()
        if not key:
            raise RuntimeError("缺少推理服务凭据。")
        headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json",
                   "Cache-Control": "no-cache", "X-Request-ID": rid or str(uuid.uuid4())}
        req = Request(url, data=None if payload is None else json.dumps(payload).encode(), headers=headers)
        try:
            with self.http.open(req, timeout=timeout) as response:
                if response.status != 200:
                    raise RuntimeError("推理入口应答异常。")
                return json.loads(response.read(2_000_000)), response.headers.get("X-Qwen-Node")
        except HTTPError as e:
            if e.code in (502, 503, 504):
                raise ServiceUnavailable(f"推理入口返回 HTTP {e.code}。") from None
            raise RuntimeError(f"推理入口返回 HTTP {e.code}。") from None
        except (TimeoutError, ConnectionError):
            raise ServiceUnavailable("推理入口暂时无法连接。") from None
        except (OSError, ValueError):
            raise RuntimeError("无法连接推理入口或响应无效。") from None

    def backup(self, automatic=False):
        route = AUTO if automatic else BACKUP
        if automatic:
            # The deployed gateway re-probes /health and /v1/models every three seconds.
            # The local gate is already closed; wait for positive observation, never a fixed sleep.
            deadline = time.monotonic() + 15
            while True:
                status, _ = self._get(GATEWAY + "/gateway/status")
                states = {n["id"]: n.get("online") for n in status.get("nodes", [])}
                if states.get(BACKUP) is False:
                    raise ServiceUnavailable("书房 3060 已离线。")
                if (states.get(PRIMARY) is False and states.get(BACKUP) is True
                        and status.get("preferred") == BACKUP):
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError("网关未确认客厅暂停接单且书房可用。")
                time.sleep(1)
        return self._probe_route(route, BACKUP)

    def _probe_route(self, route, expected):
        started = time.monotonic()
        rid = str(uuid.uuid4())
        body = {"model": route, "messages": [{"role": "user", "content": "Reply with OK only."}],
                "max_tokens": 12, "stream": False, "temperature": 0, "thinking_budget_tokens": 0,
                "chat_template_kwargs": {"enable_thinking": False}}
        try:
            data, node = self._get(GATEWAY + "/v1/chat/completions", body, 25, rid)
        except ServiceUnavailable:
            raise
        except RuntimeError as e:
            if expected == PRIMARY:
                raise RuntimeError(f"客厅统一入口推理验证失败。{e}") from None
            raise RuntimeError(f"书房 3060 接管验证失败。{e}") from None
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, TypeError, IndexError):
            text = ""
        if node != expected or not isinstance(text, str) or not text.strip():
            raise RuntimeError("统一入口没有返回目标节点的有效推理结果。")
        return dict(request_id=rid, response_id=data.get("id"), node=node, route=route,
                    elapsed_ms=round((time.monotonic() - started) * 1000))

    @staticmethod
    def _matches(pid, exe):
        try:
            return Path(psutil.Process(pid).exe()).resolve() == exe.resolve()
        except (psutil.Error, TypeError, OSError):
            return False

    def check_front(self):
        for sock in psutil.net_connections("tcp"):
            if sock.status != psutil.CONN_LISTEN:
                continue
            if sock.laddr.port == 8081 and not self._matches(sock.pid, self.caddy):
                raise RuntimeError("8081 由其他服务占用，请先通过原启动器关闭。")
        cfg = read_config(self.root)
        if not self.caddy.is_file() or not (self.root / "scripts/qwen4-chat.Caddyfile").is_file():
            raise RuntimeError("本机聊天入口文件缺失。")
        if cfg.get("EnableTunnel") and (not self.frp.is_file() or not (self.root / "frp/frpc.toml").is_file()):
            raise RuntimeError("本机 FRP 配置缺失。")

    def front(self):
        self.check_front()
        programs = [(self.caddy, ["run", "--config", str(self.root / "scripts/qwen4-chat.Caddyfile"),
                                  "--adapter", "caddyfile"])]
        if read_config(self.root).get("EnableTunnel"):
            programs.append((self.frp, ["-c", str(self.root / "frp/frpc.toml")]))
        for exe, args in programs:
            if any(self._matches(p.pid, exe) for p in psutil.process_iter(["name"])
                   if (p.info["name"] or "").lower() == exe.name.lower()):
                continue
            # These are the existing front ends. Leave both running during a drain.
            proc = subprocess.Popen([str(exe), *args], cwd=self.root, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    creationflags=CREATE_HIDDEN)
            time.sleep(1.25)
            if proc.poll() is not None:
                raise RuntimeError(f"{exe.stem} 启动失败，请检查原有配置。")

    def verify_front(self, settings):
        data, _ = self._get("http://127.0.0.1:8081/v1/models")
        if not any(m.get("owned_by") == "basalt" and m.get("id") == "qwen4-35b-a3b"
                   for m in data.get("data", [])):
            raise RuntimeError("聊天入口未连接到本机 Basalt。")
        proof = None
        if read_config(self.root).get("EnableTunnel"):
            deadline = time.monotonic() + 35
            while True:
                try:
                    status, _ = self._get(GATEWAY + "/gateway/status")
                    if status.get("preferred") == PRIMARY:
                        break
                except RuntimeError:
                    pass
                if time.monotonic() >= deadline:
                    raise RuntimeError("统一网关未确认客厅恢复，请核查 FRP 后重试。")
                time.sleep(1.5)
            proof = self._probe_route(AUTO, PRIMARY)
        suffix = "-Uncensored" if settings["variant"] == "Uncensored" else ""
        selection = self.root / ".cache/desktop-launcher/qwen4-model.txt"
        selection.parent.mkdir(parents=True, exist_ok=True)
        selection.write_text(f"Qwen4-35B-A3B{suffix}-NVFP4.basalt", encoding="utf-8")
        return proof
