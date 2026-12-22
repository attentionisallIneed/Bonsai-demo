"""Local mode switch for the study PC. Run with the adjacent Imagen venv."""
import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib import request

from filelock import FileLock, Timeout
import psutil

ROOT = Path(__file__).resolve().parents[2]
WORK = ROOT / ".cache" / "qwen4-3060"
RESIDENT = WORK / "resident"
STOP = WORK / "stop"
IMAGEN = ROOT.parent / "imagen"
os.environ["H3_PORT"] = "8189"
os.environ["NO_PROXY"] = "*"
sys.path.insert(0, str(IMAGEN / "inference"))
import comfy_control as h3


class Blocked(Exception):
    """Safe, user-visible explanation of a refused transition."""


class LocalOnly(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def idle_slot():
    try:
        key = (Path(os.environ["LOCALAPPDATA"]) / "Qwen4-3060" / "api.key").read_text().strip()
        req = request.Request("http://127.0.0.1:18081/slots", headers={"Authorization": "Bearer " + key})
        with request.build_opener(request.ProxyHandler({}), LocalOnly()).open(req, timeout=3) as res:
            slots = json.load(res)
        return len(slots) == 1 and slots[0]["is_processing"] is False
    except Exception:
        return False


def running(pid, name):
    try:
        return bool(pid) and psutil.Process(pid).name().lower() == name
    except psutil.Error:
        return False


def read_llm():
    try:
        data = json.loads((RESIDENT / "status.json").read_bytes())
    except (ValueError, OSError):
        data = {}
    fresh = -2 <= time.time() - data.get("at", 0) < 15
    listeners = {c.pid for c in psutil.net_connections("tcp")
                 if c.status == "LISTEN" and c.laddr.port == 18081}
    stopped = STOP.exists()
    result = {"state": "unknown", "busy": False, "listening": bool(listeners), "frp": False}
    if fresh and data.get("state") == "ready" and not stopped:
        pid = data.get("pid")
        if listeners == {pid} and running(pid, "llama-server.exe"):
            result.update(state="ready", pid=pid, busy=data.get("busy") is not False,
                          vision=data.get("vision", "off"), context=data.get("context"),
                          frp=running(data.get("frpc"), "frpc.exe"))
    elif fresh and data.get("state") == "paused" and stopped and not listeners:
        result["state"] = "paused"
    elif fresh and data.get("state") == "retry" and not stopped:
        result["state"] = "loading"
    elif fresh and stopped and data.get("state") != "paused":
        result["state"] = "pausing"
    return result


def snapshot():
    llm = read_llm()
    image = h3.status()
    if image["state"] == "stopped":
        mode = {"ready": "llm", "paused": "idle"}.get(llm["state"], llm["state"])
    elif llm["state"] != "paused":
        mode = "conflict"
    else:
        mode = {"running": "image", "starting": "starting"}.get(image["state"], "unknown")
    return dict(mode=mode, llm=llm, image=image, at=time.time())


def require_stopped(*, wait=False):
    img = h3.status()
    if wait:
        # The Windows venv launcher can outlive the listening process briefly.
        deadline = time.monotonic() + 4
        while img["state"] == "starting" and time.monotonic() < deadline:
            time.sleep(0.25)
            img = h3.status()
    if img["state"] != "stopped" or img.get("active") or img.get("batches"):
        raise Blocked("H3 尚未完全退出或有生图任务，已取消启动推理。")


def pause_llm():
    initial = read_llm()
    if initial["state"] == "paused":
        return
    if initial["state"] != "ready" or initial["busy"] or not idle_slot():
        raise Blocked("推理忙碌或无法确认空闲，没有暂停服务。")
    time.sleep(0.6)
    current = read_llm()
    if (current["state"] != "ready" or current["pid"] != initial["pid"]
            or current["busy"] or not idle_slot()):
        raise Blocked("推理状态已变化，已取消切换。")
    STOP.touch(exist_ok=False)
    marker = STOP.stat()
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if not STOP.exists():
            raise Blocked("后台取消了暂停请求，请在推理空闲时重试。")
        if read_llm()["state"] == "paused":
            return
        time.sleep(0.4)
    if STOP.exists():
        current_marker = STOP.stat()
        if (marker.st_ino, marker.st_mtime_ns) == (current_marker.st_ino, current_marker.st_mtime_ns):
            require_stopped()
            STOP.unlink(missing_ok=True)
    raise Blocked("未收到推理暂停回执，未启动 H3。请检查推理日志和当前状态。")


def ensure_task():
    # The legacy shortcut and the service use the same profile, task and stop flag.
    script = ("$ErrorActionPreference='Stop'; $t=Get-ScheduledTask -TaskName StudyQwen3060; "
              "if ($t.State -ne 'Running') {Start-ScheduledTask -InputObject $t}")
    try:
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                       check=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Blocked("无法启动 StudyQwen3060 计划任务，请检查任务权限。") from exc


def start_llm():
    require_stopped()
    llm = read_llm()
    if llm["state"] == "ready":
        return
    if llm["listening"] or llm["state"] == "pausing":
        raise Blocked("推理端口未释放或仍在切换，未更改服务。")
    if llm["state"] != "paused":
        ensure_task()
    require_stopped()
    STOP.unlink(missing_ok=True)
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        if STOP.exists():
            raise Blocked("推理启动已被其他操作暂停。")
        llm = read_llm()
        if llm["state"] == "ready" and llm["frp"]:
            return
        time.sleep(1)
    raise Blocked("等待推理自检超时，后台仍可能重试。请查看推理日志。")


def check_image_install():
    from dotenv import dotenv_values
    settings = dotenv_values(IMAGEN / ".env.local")
    if (settings.get("LOCAL_IMAGE_BACKEND") != "comfyui" or
            settings.get("LOCAL_IMAGE_BASE_URL", "").rstrip("/") not in
            ("http://127.0.0.1:8189", "http://localhost:8189")):
        raise Blocked("Imagen 未配置为本机 8189 的 ComfyUI，已取消切换。")
    files = [h3.MAIN, IMAGEN / "scripts/open_imagen.py",
             h3.RUNTIME / "models/diffusion_models/minimax_h3_image_pruned_w4a8.safetensors",
             h3.RUNTIME / "models/text_encoders/qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
             h3.RUNTIME / "models/vae/minimax_h3_image_vae_fp16.safetensors"]
    if any(not p.is_file() or not p.stat().st_size for p in files):
        raise Blocked("找不到完整的 H3 模型或程序，已取消切换。")


def switch(target, report):
    # Shared with Imagen's web controls. Do not start a second CLI while holding it.
    with FileLock(str(h3.RUNTIME / "control.lock"), timeout=0):
        state = snapshot()
        mode = state["mode"]
        if target == "stop-llm" and state["llm"]["state"] == "paused":
            return "书房推理已暂停。"
        if target == "start-llm" and mode == "image":
            raise Blocked("H3 正在运行，请在书房模型控制台切回 LLM。")
        target = {"start-llm": "llm", "stop-llm": "idle"}.get(target, target)
        if target == mode:
            return "已在所选模式，保留现有服务。"
        if mode == "unknown" and target == "llm" and not state["llm"]["listening"]:
            require_stopped()
        elif mode not in ("llm", "image", "idle"):
            raise Blocked("服务状态未确认或正在切换，未对进程执行操作。")
        if state["llm"]["busy"] or state["image"].get("active") or state["image"].get("batches"):
            raise Blocked("有推理或生图任务，请等本批任务完成后再切换。")
        if target == "image":
            check_image_install()
        if mode == "llm":
            report("复核空闲槽位，等待推理和 FRP 退出…")
            pause_llm()
        if mode == "image":
            report("检查生图批次和队列，等待 H3 释放显存…")
            try:
                h3.control("stop")
            except Exception as exc:
                raise Blocked("无法安全停止 H3，请检查任务队列和生图日志。") from exc
            require_stopped(wait=True)
        if target == "llm":
            report("正在加载 Qwen4，等待图文自检和 FRP 启动…")
            start_llm()
            return "书房推理已就绪。公网状态以网关更新为准。"
        if target == "idle":
            return "已待机。书房推理将保持暂停，直至手动恢复。"
        report("正在启动 Imagen 专用的 H3 生图服务…")
        try:
            if read_llm()["state"] != "paused" or h3.control("start")["state"] != "running":
                raise Blocked("未收到就绪回执。")
        except Exception as exc:
            logging.warning("H3 start: %s", type(exc).__name__)
            if mode == "llm":
                try:
                    require_stopped(wait=True)
                    report("H3 启动失败，正在恢复原来的推理服务…")
                    start_llm()
                except Exception as recovery:
                    raise Blocked("H3 启动异常，未确认推理恢复。请核实两端状态和日志。") from recovery
                raise Blocked("H3 启动失败，已恢复原来的推理服务。请查看生图日志。") from exc
            raise Blocked("H3 尚未就绪，请查看生图日志。") from exc
        return "H3 生图服务已就绪。打开 Imagen 后选择本地 H3，使用后请切回 LLM。"


def send(data):
    try:
        print(json.dumps(data), flush=True)
        return True
    except OSError:
        return False  # Closing the window must not interrupt an accepted switch.


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["watch", "status", "llm", "idle", "image", "start-llm", "stop-llm"])
    args = parser.parse_args()
    if args.action in ("status", "watch"):
        while True:
            try:
                result = dict(ok=True, **snapshot())
            except Exception as exc:
                result = dict(ok=False, mode="unknown", reason=type(exc).__name__,
                              message="无法确认 H3 或推理状态，请检查本机端口、进程和日志。")
            if not send(result) or args.action != "watch":
                return 0 if result["ok"] else 1
            time.sleep(2)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        handlers=[RotatingFileHandler(RESIDENT / "modes.log", maxBytes=262144,
                                                      backupCount=2, encoding="utf-8")])
    def report(message):
        logging.info("%s %s", args.action, message)
        send({"progress": message})

    ok = False
    try:
        message = switch(args.action, report)
        ok = True
    except Timeout:
        message = "另一项操作正在进行，请稍后重试。"
    except Blocked as exc:
        message = str(exc)
    except Exception as exc:
        message = "操作失败，请核对当前模式和日志（%s）。" % type(exc).__name__
    logging.info("%s ok=%s %s", args.action, ok, message)
    send(dict(ok=ok, message=message))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
