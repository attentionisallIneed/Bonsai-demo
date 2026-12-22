"""Windows 3060 resident supervisor. Uses the same lock and stop flag as deploy."""
import ctypes, json, logging, msvcrt, os, subprocess, time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib import request
import deploy as d

root = d.WORK / "resident"
root.mkdir(exist_ok=True)
private = Path(os.environ["LOCALAPPDATA"]) / "Qwen4-3060"
stop = d.WORK / "stop"
ready = d.WORK / "ready.json"
os.environ["NO_PROXY"] = "*"

def job():
    # Close all children if Task Scheduler terminates this supervisor.
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = ctypes.c_void_p
    handle = ctypes.c_void_p(k.CreateJobObjectW(None, None))
    info = ctypes.create_string_buffer(144)
    ctypes.c_ulong.from_buffer(info, 16).value = 0x2000
    if not k.SetInformationJobObject(handle, 9, info, len(info)) or not k.AssignProcessToJobObject(handle, ctypes.c_void_p(-1)):
        raise ctypes.WinError(ctypes.get_last_error())

def save(path, data):
    tmp = path.with_suffix(".tmp")
    for _ in range(6):
        try:
            tmp.write_text(json.dumps(data), encoding="utf8")
            tmp.replace(path)
            return
        except OSError:
            time.sleep(0.1)
    logging.warning("cannot update %s", path.name)

def clear_ready():
    try:
        ready.unlink(missing_ok=True)
    except OSError:
        logging.warning("cannot remove ready marker")

def close(p):
    if p and p.poll() is None:
        p.terminate()
        p.wait(15)

def spawn(args, env):
    return subprocess.Popen(args, env=env, creationflags=d.HIDDEN, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def read_slots(key, timeout=6):
    req = request.Request(d.LOCAL + "/slots", headers={"Authorization": "Bearer " + key})
    local = request.build_opener(request.ProxyHandler({}), d.NoRedirect())
    with local.open(req, timeout=timeout) as response:
        if response.status != 200:
            raise ValueError("slots")
        return json.load(response)

def should_pause(server, verified, key):
    # A paused worker must retain its stop marker, including across reboots.
    if server is None or not verified or server.poll() is not None:
        return True
    try:
        marker = stop.stat()
        try:
            slots = read_slots(key, timeout=2)
            idle = (isinstance(slots, list) and len(slots) == 1
                    and isinstance(slots[0], dict) and slots[0].get("is_processing") is False)
        except Exception:
            idle = False
        # The operator may have withdrawn or replaced the request during the probe.
        current = stop.stat()
        if (marker.st_ino, marker.st_mtime_ns) != (current.st_ino, current.st_mtime_ns):
            return False
        if idle or server.poll() is not None:
            return True
        stop.unlink()
        logging.warning("pause cancelled: slot busy or idle state unavailable")
    except FileNotFoundError:
        pass
    except OSError:
        logging.warning("pause deferred: cannot inspect or clear stop marker")
        time.sleep(1)
    return False

def run():
    server = tunnel = None
    verified = False
    key = None
    retry = 5
    try:
        while True:
            if stop.exists() and should_pause(server, verified, key):
                close(tunnel)
                close(server)
                server = tunnel = None
                retry = 5
                clear_ready()
                save(root/"status.json", dict(state="paused", at=time.time()))
                time.sleep(3)
                continue
            try:
                if server and server.poll() is not None:
                    raise ChildProcessError()
                if not server:
                    close(tunnel)
                    tunnel = None
                    clear_ready()
                    profile = json.loads((d.WORK/"profile.json").read_bytes())
                    vision = profile.get("vision", "off")
                    models = [d.MODELS/a[0] for a in d.ASSETS["model"]]
                    if any(m.stat().st_size != a[1] for m,a in zip(models,d.ASSETS["model"])):
                        raise ValueError("shards")
                    keyfile = private/"api.key"
                    key = keyfile.read_text().strip()
                    env = d.cuda_environment()
                    args = d.server_command(d.WORK/"b13098-cuda12/llama-server.exe",models[0],keyfile,**profile)
                    args += ["--chat-template-file", d.direct_template(models[0],root)]
                    server = spawn(args,env)
                    started = time.time()
                    verified = False
                    logging.info("loading pid=%d",server.pid)
                if server.poll() is not None:
                    raise ChildProcessError()
                slots = read_slots(key)
                if len(slots)!=1 or slots[0]["n_ctx"]<profile["context"]:
                    raise ValueError("slot")
                if not verified:
                    d.verify_api(d.LOCAL,key)
                    if vision != "off":
                        d.verify_vision(key)
                    verified = True
                    logging.info("verified %.2fs vision=%s",time.time()-started,vision)
                if not tunnel or tunnel.poll() is not None:
                    if tunnel:
                        tunnel = None
                        raise ConnectionError()
                    exe = d.WORK/Path(d.ASSETS["frp"][0]).stem/"frpc.exe"
                    config = root/"frpc.toml"
                    config.write_text((d.HERE/"frpc.toml").read_text().replace("loginFailExit = true","loginFailExit = false"))
                    tunnel = spawn([exe,"-c",config],{**env,**d.frp_settings(private)})
                    tunnel_start = time.time()
                    logging.info("frpc pid=%d",tunnel.pid)
                save(root/"status.json",dict(state="ready",busy=slots[0]["is_processing"],at=time.time(),
                     pid=server.pid,frpc=tunnel.pid,context=slots[0]["n_ctx"],vision=vision))
                if not ready.exists():
                    save(ready,dict(base_url="https://llm.fate-gpt.com/v1",model="qwen4-3060",vision=vision))
                if time.time()-tunnel_start>120:
                    retry=5
                delay=4
            except Exception as e:
                clear_ready()
                delay=retry
                if server and server.poll() is None and not verified and time.time()-started<180:
                    delay=3
                else:
                    retry=min(120,retry*2)
                if server and server.poll() is not None:
                    close(tunnel)
                    tunnel=server=None
                logging.warning("%s retry=%d",type(e).__name__,delay)
                save(root/"status.json",dict(state="retry",at=time.time(),error=type(e).__name__))
            for _ in range(delay):
                if stop.exists():
                    break
                time.sleep(1)
    finally:
        close(tunnel)
        close(server)
        ready.unlink(missing_ok=True)

if __name__=="__main__":
    import sys
    if "--worker" not in sys.argv:
        delay = 5
        while True:
            before = time.monotonic()
            result = subprocess.run([sys.executable, "-X", "utf8", __file__, "--worker"],
                                    creationflags=d.HIDDEN)
            if result.returncode == 0:
                break
            if time.monotonic() - before > 300:
                delay = 5
            time.sleep(delay)
            delay = min(120, delay*2)
        sys.exit(0)
    with (d.WORK/"run.lock").open("a+b") as lock:
        lock.seek(0)
        msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        logging.basicConfig(level=logging.INFO,format="%(asctime)s %(message)s",
            handlers=[RotatingFileHandler(root/"service.log",maxBytes=1048576,backupCount=5)])
        try:
            job()
            run()
        except Exception:
            logging.exception("supervisor exited")
            raise




