"""Run the Windows RTX 3060 API with optional vision and publish a measured instance."""
import argparse
from contextlib import ExitStack, contextmanager
import csv
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from urllib import error, request
from urllib.parse import urlsplit
import zipfile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
WORK = ROOT / ".cache/qwen4-3060"
MODELS = ROOT / "models/qwen4-3060"
ASSETS = json.loads((HERE / "assets.json").read_text())
ALIAS = "qwen4-35b-a3b-uncensored"
LOCAL = "http://127.0.0.1:18081"
PUBLIC = "https://llm2.fate-gpt.com"
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def fetch(folder, base, asset):
    name, size, digest = asset
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    partial = folder / (name + ".part")
    source = path if path.exists() else partial
    if source == partial and (not partial.exists() or partial.stat().st_size < size):
        print(f"Downloading {name}", flush=True)
        subprocess.run(["curl.exe", "--fail", "--location", "--show-error", "--silent",
                        "--retry", "5", "--connect-timeout", "30", "--speed-time", "90",
                        "--speed-limit", "1024", "--continue-at", "-", "--output", partial,
                        base + "/" + name], check=True)
    sha = hashlib.sha256()
    with source.open("rb") as file:
        for block in iter(lambda: file.read(4 << 20), b""):
            sha.update(block)
    if source.stat().st_size != size or sha.hexdigest() != digest:
        # Keep a bad completed download for inspection, allow a fresh retry.
        source.replace(folder / (name + ".invalid"))
        raise RuntimeError(f"Size or SHA-256 mismatch for {name}. Re-run to download again.")
    if source == partial:
        partial.replace(path)
    return path


def prepare_runtime():
    runtime = WORK / "b13098-cuda12"
    runtime.mkdir(exist_ok=True)
    for asset in ASSETS["runtime"]:
        archive = fetch(WORK, ASSETS["runtime_base"], asset)
        with zipfile.ZipFile(archive) as package:
            for item in package.infolist():
                name = Path(item.filename).name
                if name.lower().endswith(".dll") or name == "llama-server.exe":
                    with package.open(item) as src, (runtime / name).open("wb") as dst:
                        shutil.copyfileobj(src, dst)
    return runtime / "llama-server.exe"


def cuda_environment():
    output = subprocess.check_output(["nvidia-smi", "--query-gpu=name,uuid,memory.total,memory.free,driver_version",
                                      "--format=csv,noheader,nounits"], text=True)
    for name, uuid, total, free, driver in csv.reader(output.splitlines(), skipinitialspace=True):
        if re.search(r"\bRTX 3060(?: Laptop GPU)?$", name, re.I):
            print(f"{name}, {free}/{total} MiB free, driver {driver}", flush=True)
            # Isolate this service from other model launchers on the machine.
            env = {k: v for k, v in os.environ.items() if not k.startswith(("LLAMA_", "TUNNEL_"))}
            env["CUDA_VISIBLE_DEVICES"] = uuid
            return env
    raise RuntimeError("nvidia-smi did not list an RTX 3060. Check the GPU and NVIDIA driver.")


@contextmanager
def child(args, env, log):
    with log.open("wb") as output:
        proc = subprocess.Popen(args, env=env, stdout=output, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, creationflags=HIDDEN)
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=30)


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def chat(url, key=None, stream=False):
    headers = {"Content-Type": "application/json", "User-Agent": "Qwen3060-API-Check/1.0"}
    if key:
        headers["Authorization"] = "Bearer " + key
    body = {"model": ALIAS, "stream": stream, "temperature": 0, "max_tokens": 32,
            "messages": [{"role": "user", "content": "What is 6 times 7? Reply with the number only."}]}
    req = request.Request(url + "/v1/chat/completions", data=json.dumps(body).encode(), headers=headers)
    with request.build_opener(NoRedirect()).open(req, timeout=45) as resp:
        if stream:
            if resp.headers.get_content_type() != "text/event-stream":
                raise RuntimeError("Expected an SSE response from the public API")
            content = []
            for line in resp:
                if not line.startswith(b"data:"):
                    continue
                event = line[5:].strip()
                if event == b"[DONE]":
                    return "".join(content).strip()
                for choice in json.loads(event)["choices"]:
                    content.append(choice["delta"].get("content") or "")
            raise RuntimeError("Public SSE stream ended before [DONE]")
        return json.load(resp)


def verify_api(url, key):
    try:
        chat(url)
    except error.HTTPError as exc:
        if exc.code not in (401, 403):
            raise
    else:
        raise RuntimeError(f"Unauthenticated chat succeeded at {url}")
    data = chat(url, key)
    choice = data["choices"][0]
    if (data["model"] != ALIAS or choice["finish_reason"] != "stop"
            or not re.fullmatch(r"\s*42[.!。]?\s*", choice["message"]["content"])):
        raise RuntimeError(f"Authenticated chat failed the model/answer check at {url}")


def benchmark(binary, key, run, minimum):
    report = run / "benchmark.json"
    result = subprocess.run([sys.executable, HERE.parent / "benchmark_throughput.py",
                             "--base-url", LOCAL, "--model", ALIAS, "--server-binary", binary,
                             "--modes", "off", "--concurrency", "1", "--requests", "3",
                             "--warmup", "1", "--cache", "cold", "--max-tokens", "256",
                             "--prompt-file", HERE / "prompts.json", "--output", report],
                            env={**os.environ, "BONSAI_API_KEY": key})
    data = json.loads(report.read_text(encoding="utf-8"))
    summary = data["aggregates"][0]["summary"]
    speed = summary["server_decode_tps"]["p50"]
    print(f"decode p50={speed} tok/s, prefill p50={summary['server_prompt_tps']['p50']} tok/s, "
          f"TTFT p50={summary['ttft_sec']['p50']} s. Report: {report}", flush=True)
    if (result.returncode or summary["complete_count"] != 3 or summary["retrieval_passed"] != 3
            or summary["server_decode_tps"]["count"] != 3 or not math.isfinite(speed) or speed < minimum):
        raise RuntimeError(f"Benchmark gate failed (requires 3 complete answers and p50 >= {minimum} tok/s)")


def check_running(proc, log):
    if proc.poll() is not None:
        raise RuntimeError(f"Process exited with status {proc.returncode}. See {log}")
    if (WORK / "stop").exists():
        raise KeyboardInterrupt


def frp_settings(folder):
    path = folder / "qwen4-3060.frp.json"
    if not path.is_file():
        raise RuntimeError(f"Install the private FRP settings in {path} before publishing.")
    settings = json.loads(path.read_text(encoding="utf-8-sig"))
    host = settings.get("serverAddr", "")
    token = settings.get("token", "")
    if not re.fullmatch(r"[A-Za-z0-9.-]+", host) or not re.fullmatch(r"[A-Za-z0-9_.+/=-]+", token):
        raise ValueError(f"Invalid serverAddr or token in {path}")
    return {"QWEN3060_FRP_HOST": host, "QWEN3060_FRP_TOKEN": token}


def start_frp(stack, env, settings, log):
    try:
        archive = fetch(WORK, ASSETS["frp_base"], ASSETS["frp"])
    except subprocess.CalledProcessError:
        # GitHub's release page can reset the connection before the CDN redirect.
        name = ASSETS["frp"][0]
        with request.urlopen(request.Request(ASSETS["frp_api"],
                             headers={"Accept": "application/octet-stream"}), timeout=60) as src:
            with (WORK / (name + ".part")).open("wb") as dst:
                shutil.copyfileobj(src, dst)
        archive = fetch(WORK, ASSETS["frp_base"], ASSETS["frp"])
    with zipfile.ZipFile(archive) as package:
        exe = Path(package.extract(archive.stem + "/frpc.exe", WORK))
    config = HERE / "frpc.toml"
    frp_env = {**env, **settings}
    subprocess.run([exe, "verify", "-c", config], env=frp_env, check=True, creationflags=HIDDEN)
    return stack.enter_context(child([exe, "-c", config], frp_env, log))


def start_cloudflare(stack, env, run, log):
    exe = fetch(WORK, ASSETS["tunnel_base"], ASSETS["tunnel"])
    # Keep this checkout independent of the user's other cloudflared ingress rules.
    config = run / "cloudflared.yml"
    config.write_text("{}\n", encoding="ascii")
    args = [exe, "tunnel", "--config", config, "--no-autoupdate"]
    public = os.getenv("QWEN3060_PUBLIC_URL", "").rstrip("/")
    token = os.getenv("TUNNEL_TOKEN")
    if public or token:
        if not token or not re.fullmatch(r"https://[A-Za-z0-9.-]+", public):
            raise ValueError("A named tunnel requires TUNNEL_TOKEN and an HTTPS origin in QWEN3060_PUBLIC_URL.")
        args += ["run"]
        env = {**env, "TUNNEL_TOKEN": token}
    else:
        args += ["--url", LOCAL]
    return stack.enter_context(child(args, env, log)), public


def publish(stack, key, env, run, server, frp):
    log = run / "tunnel.log"
    if frp:
        tunnel = start_frp(stack, env, frp, log)
        public = PUBLIC
    else:
        tunnel, public = start_cloudflare(stack, env, run, log)
    deadline = time.monotonic() + 150
    while time.monotonic() < deadline:
        check_running(server, run / "server.log")
        check_running(tunnel, log)
        if frp:
            status = log.read_text(errors="replace")
            if "start error" in status:
                raise RuntimeError(f"FRP registration failed. See {log}")
            if "[qwen4-3060] start proxy success" not in status:
                time.sleep(1)
                continue
        if not public:
            match = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com\b", log.read_text(errors="replace"))
            if match:
                public = match.group()
        if public:
            try:
                verify_api(public, key)
                if frp and not re.fullmatch(r"42[.!。]?", chat(public, key, stream=True)):
                    raise RuntimeError("Unexpected answer from public SSE chat")
                return tunnel, public
            except (error.URLError, TimeoutError) as exc:
                print(f"Waiting for HTTPS route ({exc})", flush=True)
        time.sleep(3)
    raise RuntimeError(f"Public HTTPS verification timed out. See {log}")


def api_key(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        with path.open("x", encoding="ascii") as output:
            output.write(secrets.token_urlsafe(32) + "\n")
    key = path.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{32,128}", key):
        raise ValueError(f"Invalid API key file: {path}")
    return key


# Only patch the pinned ExpertsFirst GGUF. Keep the original file and all
# reasoning-on / tool serialization branches intact, including special tokens.
TEMPLATE_SHA256 = "fa5c7fb06ab489f810663114f507c0473460162d89721c3b6b85081a1b65da4f"
EFFORT_HEADER = r"{{- '<|im_start|>system\n' + 'Reasoning effort is set to ' + effort + '.' -}}"


def direct_template(model, run):
    # The verified first shard has this GGUF string in the first 11 MiB.
    # Match key length, name, STRING type, then the uint64 value length.
    name = b"tokenizer.chat_template"
    field = len(name).to_bytes(8, "little") + name + (8).to_bytes(4, "little")
    with model.open("rb") as src:
        header = src.read(16 << 20)
    offset = header.find(field)
    if offset == -1:
        raise ValueError("Missing Qwen4 template in pinned GGUF")
    offset += len(field)
    size = int.from_bytes(header[offset:offset + 8], "little")
    template = header[offset + 8:offset + 8 + size]
    if len(template) != size or hashlib.sha256(template).hexdigest() != TEMPLATE_SHA256:
        raise ValueError("Unknown Qwen4 template; review the model before overriding it")
    text = template.decode("utf-8")
    if text.count(EFFORT_HEADER) != 1:
        raise ValueError("Expected a single Qwen4 effort header")
    direct = r"{%- if effort == 'off' -%}{{- '\nAnswer directly.' -}}{%- endif -%}"
    dest = run / "qwen4-direct.jinja"
    dest.write_bytes(text.replace(EFFORT_HEADER, EFFORT_HEADER + "\n" + direct).encode("utf-8"))
    return dest


def vision_args(vision):
    if vision == "off":
        return ["--no-mmproj"]
    if vision not in ("cpu", "gpu"):
        raise ValueError("vision must be off, cpu or gpu")
    name, size, _ = ASSETS["mmproj"]
    projector = MODELS / name
    if not projector.is_file() or projector.stat().st_size != size:
        raise ValueError(f"Missing or incomplete vision projector: {projector}")
    return ["--mmproj", projector, "--no-mmproj-offload" if vision == "cpu" else "--mmproj-offload"]


def verify_vision(key):
    req = request.Request(LOCAL + "/props", headers={"Authorization": "Bearer " + key})
    with request.build_opener(NoRedirect()).open(req, timeout=10) as resp:
        if json.load(resp).get("modalities", {}).get("vision") is not True:
            raise RuntimeError("Local server started without image input")


def server_command(binary, model, keyfile, *, context, reserve_mib, cache_ram_mib, port=18081,
                   parallel=1, kv_type="f16", ctx_checkpoints=32, vision="off"):
    # The profile defines the window per client. Separate slots must not split it.
    slots = ["--no-kv-unified", "--no-cache-idle-slots"] if parallel > 1 else []
    return [binary, "-m", model, "--alias", ALIAS, "--host", "127.0.0.1", "--port", str(port),
            "--device", "CUDA0", "--fit", "on", "--fit-target", str(reserve_mib),
            "-c", str(context * parallel), "-np", str(parallel), *slots, "-b", "128", "-ub", "64",
            "--cache-type-k", kv_type, "--cache-type-v", kv_type, "--ctx-checkpoints", str(ctx_checkpoints),
            "--load-mode", "mmap", "--lazy-mode", "on", "-fa", "on", "--jinja",
            "--cache-ram", str(cache_ram_mib), "--reasoning", "off", *vision_args(vision),
            "--no-agent", "--no-ui", "--log-verbosity", "4", "--api-key-file", keyfile]


def verify_slots(key, context, parallel):
    req = request.Request(LOCAL + "/slots", headers={"Authorization": "Bearer " + key})
    with request.build_opener(NoRedirect()).open(req, timeout=10) as resp:
        slots = json.load(resp)
    if len(slots) != parallel or any(slot.get("n_ctx", 0) < context for slot in slots):
        raise RuntimeError(f"Expected {parallel} slots with at least {context} tokens each")


def deploy(args):
    import msvcrt
    WORK.mkdir(parents=True, exist_ok=True)
    with (WORK / "run.lock").open("a+b") as lock, ExitStack() as stack:
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        (WORK / "stop").unlink(missing_ok=True)
        (WORK / "ready.json").unlink(missing_ok=True)
        run = ROOT / "performance-results/qwen4-3060" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        run.mkdir(parents=True)
        env = cuda_environment()
        private = Path(os.environ["LOCALAPPDATA"]) / "Qwen4-3060"
        frp = frp_settings(private) if args.publish and args.tunnel == "frp" else None
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", urlsplit(LOCAL).port))
        binary = prepare_runtime()
        devices = subprocess.check_output([binary, "--list-devices"], env=env, text=True, stderr=subprocess.STDOUT)
        if not re.search(r"CUDA0: [^\n]*RTX 3060\b", devices):
            raise RuntimeError(f"CUDA runtime could not select the RTX 3060:\n{devices}")
        MODELS.mkdir(parents=True, exist_ok=True)
        needed = 0
        assets = list(ASSETS["model"])
        if args.vision != "off":
            assets.append(ASSETS["mmproj"])
        for name, size, _ in assets:
            if not (MODELS / name).exists():
                partial = MODELS / (name + ".part")
                needed += max(0, size - (partial.stat().st_size if partial.exists() else 0))
        if shutil.disk_usage(MODELS).free < needed + (256 << 20):
            raise RuntimeError(f"Insufficient disk space for {needed:,} remaining model bytes and run logs")
        shards = []
        for item in assets:
            if (WORK / "stop").exists():
                raise KeyboardInterrupt
            shards.append(fetch(MODELS, ASSETS["model_base"], item))
        if (WORK / "stop").exists():
            raise KeyboardInterrupt
        keyfile = private / "api.key"
        key = api_key(keyfile)
        args_server = server_command(binary, shards[0], keyfile, context=args.context,
                                     parallel=args.parallel, kv_type=args.kv_type, ctx_checkpoints=args.ctx_checkpoints,
                                     reserve_mib=args.reserve_mib, cache_ram_mib=args.cache_ram_mib, vision=args.vision)
        if not args.stock_template:
            args_server.extend(["--chat-template-file", direct_template(shards[0], run)])
        log = run / "server.log"
        server = stack.enter_context(child(args_server, env, log))
        for _ in range(300):
            check_running(server, log)
            try:
                with request.urlopen(LOCAL + "/health", timeout=2) as response:
                    if json.load(response).get("status") == "ok":
                        break
            except (error.URLError, TimeoutError):
                pass
            time.sleep(2)
        else:
            raise RuntimeError(f"Local server failed to become ready. See {log}")
        verify_api(LOCAL, key)
        verify_slots(key, args.context, args.parallel)
        if args.vision != "off":
            verify_vision(key)
        if not re.search(r"offloaded [1-9]\d*/\d+ layers to GPU", log.read_text(errors="replace")):
            raise RuntimeError(f"Missing evidence of GPU layer offload. See {log}")
        benchmark(binary, key, run, args.min_tps)
        check_running(server, log)
        tunnel, url = publish(stack, key, env, run, server, frp) if args.publish else (None, LOCAL)
        ready = {"model": ALIAS, "base_url": url + "/v1", "key_file": str(keyfile),
                 "context": args.context, "cache_ram_mib": args.cache_ram_mib, "reserve_mib": args.reserve_mib,
                 "parallel": args.parallel, "kv_type": args.kv_type, "ctx_checkpoints": args.ctx_checkpoints,
                 "vision": args.vision, "report": str(run / "benchmark.json"), "supervisor_pid": os.getpid()}
        state = WORK / "ready.json"
        temp = state.with_suffix(".tmp")
        temp.write_text(json.dumps(ready, indent=2), encoding="utf-8")
        temp.replace(state)
        stack.callback(state.unlink, missing_ok=True)
        print(json.dumps(ready, indent=2), flush=True)
        while True:
            check_running(server, log)
            if tunnel:
                check_running(tunnel, run / "tunnel.log")
            time.sleep(2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stock-template", action="store_true", help="use the original embedded GGUF template")
    parser.add_argument("--publish", action="store_true", help="start HTTPS tunnel after local checks")
    parser.add_argument("--tunnel", choices=("frp", "cloudflare"), default="frp")
    parser.add_argument("--min-tps", type=float, default=8, help="minimum median decode tokens/s")
    parser.add_argument("--context", type=int, default=4096, help="tokens per slot")
    parser.add_argument("--parallel", type=int, choices=(1, 2), default=1)
    parser.add_argument("--kv-type", choices=("f16", "q8_0"), default="f16")
    parser.add_argument("--vision", choices=("off", "cpu", "gpu"), default="off",
                        help="load the matching Q8 vision projector on CPU or GPU")
    parser.add_argument("--ctx-checkpoints", type=int, default=32, help="maximum checkpoints per slot")
    parser.add_argument("--reserve-mib", type=int, default=768, help="VRAM headroom for automatic placement")
    parser.add_argument("--cache-ram-mib", type=int, default=8192, help="host prompt cache limit in MiB")
    parser.add_argument("--stop", action="store_true", help="request orderly shutdown of this checkout's run")
    args = parser.parse_args()
    if args.stop:
        if WORK.is_dir():
            (WORK / "stop").touch()
        return
    if not 0 <= args.cache_ram_mib <= 16384:
        parser.error("use a prompt cache limit of 0 to 16384 MiB")
    if not 0 <= args.ctx_checkpoints <= 32:
        parser.error("use 0 to 32 context checkpoints")
    if not math.isfinite(args.min_tps) or args.min_tps <= 0 or args.context < 512 or args.reserve_mib < 1:
        parser.error("use a positive throughput and VRAM margin, and context >= 512")
    if sys.platform != "win32":
        parser.error("this launcher requires Windows x64")
    try:
        deploy(args)
    except KeyboardInterrupt:
        print("Stopped.", flush=True)


if __name__ == "__main__":
    main()
