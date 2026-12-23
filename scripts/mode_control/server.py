"""Authenticated local and Tailscale-only HTTP interface; never forwarded by Caddy/FRP."""
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .control import Controller, Refused
from .machine import Machine, PRIMARY, CREATE_HIDDEN
from .h3 import write_json

ROOT = Path(__file__).resolve().parents[2]
PORT = 17863
PATH = "/control/v1/"
TAILNET = ipaddress.ip_network("100.64.0.0/10")
ID = r"[a-f0-9-]{36}"


def tailnet_ip():
    binary = Path(os.environ["ProgramFiles"]) / "Tailscale/tailscale.exe"
    try:
        result = subprocess.check_output([str(binary), "ip", "-4"], stderr=subprocess.DEVNULL,
                                         timeout=4, text=True, creationflags=CREATE_HIDDEN)
        ip = ipaddress.ip_address(result.strip())
        return str(ip) if ip in TAILNET else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


class Listener(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True

    def server_bind(self):
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()

    def verify_request(self, request, client_address):
        ip = ipaddress.ip_address(client_address[0])
        return ip.is_loopback if self.server_address[0] == "127.0.0.1" else ip in TAILNET

    def handle_error(self, request, client_address):
        # Client disconnects must never interrupt a job or log private request data.
        pass


class Handler(BaseHTTPRequestHandler):
    server_version = "QwenMode"
    sys_version = ""

    def setup(self):
        self.request.settimeout(8)
        super().setup()

    def log_message(self, *args):
        pass

    def reply(self, status, obj):
        if isinstance(obj, bytes):
            self.send_response(status)
            self.send_header("Content-Type", "audio/flac")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(obj)))
            self.end_headers()
            self.wfile.write(obj)
            return
        data = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def dispatch(self):
        ctl = self.server.controller
        auth = self.headers.get_all("Authorization", [])
        if len(auth) != 1 or not hmac.compare_digest(auth[0].encode(), self.server.auth):
            raise Refused("需要控制端凭据。", "UNAUTHORIZED", 401)
        if self.headers.get("Origin"):
            raise Refused("请使用控制中心后端连接。", "ORIGIN_DENIED", 403)
        path = self.path.removeprefix(PATH) if self.path.startswith(PATH) else ""
        if path.startswith("music/"):
            music = ctl.workers.get("music")
            if not music or not music.observe()["ready"]:
                raise Refused("音乐服务未就绪。")
            return music.forward(self.command, path[5:], self)
        if self.command == "GET":
            if path == "status":
                return 200, ctl.status()
            if path == f"nodes/{PRIMARY}/status":
                return 200, ctl.status()["nodes"][0]
            match = re.fullmatch(rf"(transitions|video-jobs)/({ID})", path)
            if match:
                return 200, ctl.resource("jobs" if match[1] == "video-jobs" else "transitions", match[2])
        else:
            if (self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1
                    or self.headers.get_content_type() != "application/json"):
                raise Refused("需要 JSON 请求。", "BAD_REQUEST", 400)
            try:
                size = int(self.headers["Content-Length"])
                if not 1 <= size <= 8192:
                    raise ValueError
                body = json.loads(self.rfile.read(size).decode("utf-8"))
            except (ValueError, RecursionError):
                raise Refused("指令内容无效。", "BAD_REQUEST", 400) from None
            key = self.headers.get("Idempotency-Key", "")
            if path in ("transitions", "video-jobs"):
                return 202, ctl.request(path, body, key)
            match = re.fullmatch(rf"video-jobs/({ID})/cancel", path)
            if match:
                return 200, ctl.request("cancel", body, key, match[1])
        raise Refused("接口不存在。", "NOT_FOUND", 404)

    def do_GET(self):
        try:
            self.reply(*self.dispatch())
        except Refused as exc:
            self.reply(exc.status, dict(error=dict(type="control_error", code=exc.code,
                        message=str(exc), retryable=exc.status in (409, 503))))
        except Exception:
            self.reply(503, dict(error=dict(type="control_error", code="STATE_UNKNOWN",
                                 message="请检查本机控制器和服务状态。", retryable=True)))

    do_POST = do_GET


def listen(address, port, ctl, token):
    srv = Listener((address, port), Handler)
    srv.auth = b"Bearer " + token.encode("ascii")
    srv.controller = ctl
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def run():
    import msvcrt
    directory = Path(os.environ["LOCALAPPDATA"]) / "QwenModeControl"
    directory.mkdir(exist_ok=True)
    lock = (directory / "controller.lock").open("a+b")
    lock.seek(0)
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        return  # Another launch already owns the private controller.
    token_file = directory / "control.token"
    if not token_file.exists():
        with token_file.open("x", encoding="ascii") as f:
            f.write(secrets.token_urlsafe(36))
    token = token_file.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{48}", token):
        raise RuntimeError("Invalid local controller key")
    ctl = Controller(Machine(ROOT, directory), directory / "state.sqlite")
    stop = directory / "stop-controller"
    stop.unlink(missing_ok=True)
    local = listen("127.0.0.1", PORT, ctl, token)
    remote = None
    endpoint = directory / "endpoint.json"
    last = -100
    while True:
        if stop.exists():
            stop.unlink(missing_ok=True)
            with ctl.lock:
                if not ctl.busy() and not ctl.jobs("running") and ctl.inspect()[0] in ("idle", "game"):
                    for listener in (remote, local):
                        if listener:
                            listener.shutdown()
                            listener.server_close()
                    ctl.db.close()
                    endpoint.unlink(missing_ok=True)
                    break
        if time.monotonic() - last >= 30:
            last = time.monotonic()
            addr = tailnet_ip()
            if remote and remote.server_address[0] != addr:
                remote.shutdown()
                remote.server_close()
                remote = None
            if addr and not remote:
                try:
                    remote = listen(addr, PORT, ctl, token)
                except OSError:
                    pass  # Keep loopback available if the Tailscale interface is down.
            data = dict(pid=os.getpid(), local=f"http://127.0.0.1:{PORT}/control/v1",
                        tailscale=f"http://{addr}:{PORT}/control/v1" if remote else None)
            try:
                write_json(endpoint, data)
            except OSError:
                # Diagnostic metadata is never a reason to abandon a running job.
                last = time.monotonic() - 25
        time.sleep(.5)
    lock.close()


if __name__ == "__main__":
    run()
