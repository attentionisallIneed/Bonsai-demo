"""Build an allowlisted OFFLINE review bundle. No SSH, deploy or restart operation."""
import argparse
import hashlib
import json
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parents[2]
FILES = [
    "scripts/qwen4_gateway/gateway.py", "scripts/qwen4_gateway/control_v01.py",
    "scripts/qwen4_gateway/candidate_v01.py", "scripts/qwen4_gateway/mock_v01.py",
    "scripts/qwen4_gateway/run_mock_v01.py", "scripts/qwen4_gateway/bundle_candidate_v01.py",
    "scripts/qwen4_gateway/vendor_h3/__init__.py",
    "scripts/qwen4_gateway/vendor_h3/h3_scheduler.py",
    "scripts/qwen4_gateway/vendor_h3/motion_workflow/__init__.py",
    "scripts/qwen4_gateway/vendor_h3/motion_workflow/core.py",
    "scripts/qwen4_gateway/vendor_h3/motion_workflow/submission.py",
    "scripts/qwen4_gateway/vendor_h3/PROVENANCE.json",
    "tests/test_control_v01.py", "tests/test_qwen4_gateway.py", "tests/probe_mock_v01.py",
    "tests/test_video_security_v01.py", "handoff/test-video-security-v01.log",
    "handoff/SECURITY-FIX-V01.md",
    "scripts/qwen4_gateway/sleep_v01.py",
    "handoff/contract-v0.1.fixture.json", "handoff/CONTROL-V01.md",
    "handoff/test-control-v01.log", "handoff/test-legacy-gateway.log",
    "handoff/api-entrypoint-evidence.json",
]
def build(output):
    manifest = []
    with zipfile.ZipFile(output, "x", zipfile.ZIP_DEFLATED) as archive:
        for name in FILES:
            file = ROOT / name
            if file.is_symlink() or not file.is_file():
                raise RuntimeError("Missing or unsafe allowlisted file: " + name)
            data = file.read_bytes()
            archive.writestr(name, data)
            manifest.append({"path": name, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)})
        archive.writestr("MANIFEST.json", json.dumps({
            "kind": "offline-review-only", "contract": "0.1", "simulation": True,
            "source_base": "08b9e8de99674df2e1de76e92d3790d55a97c950", "files": manifest}, indent=2))
    return {"path": str(output), "sha256": hashlib.sha256(Path(output).read_bytes()).hexdigest()}

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    print(json.dumps(build(parser.parse_args().output)))
