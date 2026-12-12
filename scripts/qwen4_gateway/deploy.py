"""Publish the gateway from the management PC. Never copy model weights or FRP tokens."""
import argparse
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import tarfile


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
WEB = ROOT / "bin/qwen4-chat-ui"
PUBLIC_SUFFIXES = {".css", ".html", ".ico", ".js", ".json", ".mjs", ".png", ".svg", ".webmanifest", ".woff2"}


def credentials():
    primary = json.loads((ROOT / ".bonsai-server.local.json").read_text(encoding="utf-8-sig"))["ApiKey"].strip()
    secondary = (Path(os.environ["LOCALAPPDATA"]) / "Qwen4-3060/api.key").read_text(encoding="utf-8-sig").strip()
    if not primary or not secondary:
        raise ValueError("Both node keys are required")
    return {"listen": "172.17.0.1", "port": 18882, "api_key": primary, "backends": {
        "qwen4-5070ti": {"url": "http://172.17.0.1:18080", "host": "127.0.0.1:8081",
                         "key": primary, "model": "qwen4-35b-a3b"},
        "qwen4-3060": {"url": "http://172.17.0.1:18081", "key": secondary,
                       "model": "qwen4-35b-a3b-uncensored"},
    }}


def bundle(include_web):
    archive = BytesIO()
    with tarfile.open(mode="w:gz", fileobj=archive) as tar:
        def add(name, data):
            info = tarfile.TarInfo(name)
            info.mode = 0o600 if name.startswith("private/") else 0o644
            info.size = len(data)
            tar.addfile(info, BytesIO(data))

        add("private/config.json", json.dumps(credentials()).encode())
        catalog = (ROOT / ".chat-skills/catalog.json").read_bytes()
        json.loads(catalog)
        add("private/catalog.json", catalog)
        for file in ("gateway.py", "ui/node-picker.css", "ui/node-picker.js", "qwen-gateway.service"):
            add(file, (HERE / file).read_bytes().replace(b"\r\n", b"\n"))
        if include_web:
            for name in ("skills-chat.html", "skills-worker.js", "skill-picker.js", "skill-picker.css"):
                if not (WEB / name).is_file():
                    raise FileNotFoundError(name)
            for file in WEB.rglob("*"):
                if file.is_file():
                    if (WEB.resolve() not in file.resolve().parents or file.suffix not in PUBLIC_SUFFIXES
                            or file.name.startswith(".") or file.name == "catalog.json"):
                        raise ValueError(f"Unexpected web asset: {file}")
                    add("web/" + file.relative_to(WEB).as_posix(), file.read_bytes())
    return archive.getvalue()


INSTALL = """
set -eu
umask 077
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
tar xzf - -C "$stage"
cd "$stage"
base=/opt/qwen-gateway
install -d -m 755 "$base" "$base/ui"
install -d -m 700 /etc/qwen-gateway
if ! PYTHONPATH="$base/lib" python3 -c 'import aiohttp, sys; sys.exit(aiohttp.__version__ != "3.14.5")' 2>/dev/null
then
    (umask 022
     python3 -m pip install --target "$base/lib" --upgrade --only-binary :all: --no-cache-dir aiohttp==3.14.5)
fi
if test -d web
then
    chmod -R u=rwX,go=rX web
    cp -a web "$base/"
fi
test -r "$base/web/skills-chat.html"
install -m 600 private/*.json /etc/qwen-gateway/
install -m 644 gateway.py "$base/"
install -m 644 ui/* "$base/ui/"
install -m 644 qwen-gateway.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable qwen-gateway.service
systemctl restart qwen-gateway.service
curl -fsS --retry 5 --retry-connrefused --retry-delay 1 http://172.17.0.1:18882/gateway/status
"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="root@FRP_SERVER or root SSH alias")
    parser.add_argument("--identity", type=Path, required=True)
    parser.add_argument("--include-web", action="store_true", help="Include the current public Llama Chat build")
    args = parser.parse_args()
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
           "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=15", "-i", str(args.identity), args.host]
    subprocess.run(ssh + [INSTALL], input=bundle(args.include_web), check=True)
