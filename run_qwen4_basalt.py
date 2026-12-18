"""Run the local Qwen4 Basalt service. Use the Python in .venv-basalt."""
import argparse
import json
import os
from pathlib import Path
import sys


def stop():
    import psutil

    listener = next((sock for sock in psutil.net_connections("tcp4")
                     if sock.laddr == ("127.0.0.1", 8082) and sock.status == psutil.CONN_LISTEN), None)
    if listener is None:
        print("Basalt is already stopped.")
        return
    process = psutil.Process(listener.pid)
    script = Path(__file__).resolve()
    if not any((Path(process.cwd()) / arg).resolve() == script
               for arg in process.cmdline()[1:] if arg.endswith(".py")):
        raise SystemExit("Port 8082 belongs to a different service.")
    children = process.children(recursive=True)
    process.terminate()
    _, remaining = psutil.wait_procs([process, *children], timeout=5)
    for child in remaining:
        child.terminate()
    _, remaining = psutil.wait_procs(remaining, timeout=5)
    if remaining:
        raise SystemExit("Basalt is still exiting.")
    print("Basalt stopped.")


def main():
    if sys.argv[1:] == ["--stop"]:
        return stop()
    root = Path(__file__).resolve().parent
    dist = root / "bin/basalt-0.7.2/basalt-v0.7.2-windows-x64"
    engine = dist / "bin/basalt.exe"
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--model", type=Path)
    selected, server_args = parser.parse_known_args()
    model = selected.model
    if model is None:
        selection = root / ".cache/desktop-launcher/qwen4-model.txt"
        filename = selection.read_text(encoding="utf-8-sig").strip() if selection.is_file() else ""
        model = root / "models/qwen4-basalt" / (filename or "Qwen4-35B-A3B-NVFP4.basalt")
    for required in (engine, model):
        if not required.is_file():
            raise SystemExit(f"Missing {required}")

    # Both Windows engines use CUDA 13. Expose the DLLs to the engine subprocess.
    os.environ["PATH"] = str(root / "bin/qwen4-cuda") + os.pathsep + os.environ["PATH"]
    key = os.environ.get("BONSAI_API_KEY")
    settings = root / ".bonsai-server.local.json"
    if settings.is_file():
        config = json.loads(settings.read_text(encoding="utf-8-sig"))
        key = key or config.get("ApiKey")
        if config.get("EnableTunnel") and not (key or "").strip():
            raise SystemExit("The public tunnel requires the configured API key.")

    sys.path.insert(0, str(dist))
    from serve import server

    # Set the API key in Python, keeping it out of the Windows process command line.
    sys.argv[1:] = [
        "--model", str(model), "--engine-bin", str(engine),
        "--alias", "qwen4-35b-a3b", "--host", "127.0.0.1", "--port", "8082",
        "--gpu", "0", "--max-context", "131072", "--max-running", "1", "--vision", "dynamic",
        "--kv", "int8", "--drafter", "dflash2", "--spec", "8", "--fit-max-tokens",
        "--temperature", "1.0", "--top-k", "20", "--top-p", "0.95", "--min-p", "0",
        *(["--api-key", key] if key else []), *server_args,
    ]
    return server.main()


if __name__ == "__main__":
    sys.exit(main())
