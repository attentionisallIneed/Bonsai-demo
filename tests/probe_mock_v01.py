"""Exercise the standalone candidate API through a disposable child process."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
child = subprocess.Popen([sys.executable, "-B", "-m", "scripts.qwen4_gateway.run_mock_v01",
                          "--mock-only", "--seconds", "8"], cwd=ROOT, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, encoding="utf-8", **options)
try:
    info = json.loads(child.stdout.readline())
    for key in ("public_base", "control_base"):
        url = urlparse(info[key])
        assert url.hostname == "127.0.0.1" and url.port not in (8081, 8082, 8192, 18080, 18081)
    observations = []
    def call(path, body=None, key=None, public=False):
        headers = {"Authorization": "Bearer " + ("fixture-public" if public else "fixture-control")}
        if key:
            headers["Idempotency-Key"] = key
        if body is not None:
            headers["Content-Type"] = "application/json"
        base = info["public_base"] if public else info["control_base"]
        request = urllib.request.Request(base + path,
                  data=json.dumps(body).encode() if body is not None else None, headers=headers)
        with urllib.request.urlopen(request, timeout=3) as response:
            result = json.load(response)
            observations.append({"path": path, "http_status": response.status,
                                 "request_id": response.headers.get("X-Request-ID"),
                                 "actual_node": response.headers.get("X-Qwen-Node")})
            return result

    status = call("/control/v1/status")
    assert status["simulation"] and status["actual_mode"] == "inference"
    call("/v1/chat/completions", {"model": "qwen4-auto", "messages": [{"role": "user", "content": "fixture"}],
                                "max_tokens": 8}, public=True)
    job = call("/control/v1/video-jobs", {"workflow_ref": "fixture-short-video", "inputs_ref": "fixture-input"}, "probe-job")
    duplicate = call("/control/v1/video-jobs", {"workflow_ref": "fixture-short-video", "inputs_ref": "fixture-input"}, "probe-job")
    assert duplicate["job_id"] == job["job_id"]
    status = call("/control/v1/status")
    transition = call("/control/v1/transitions", {"desired_mode": "video", "state_version": status["state_version"]}, "probe-video")
    for _ in range(100):
        result = call("/control/v1/video-jobs/" + job["job_id"])
        if result["state"] == "succeeded":
            break
        time.sleep(.02)
    assert result["state"] == "succeeded" and result["progress"] is None
    for _ in range(100):
        restored = call("/control/v1/status")
        if restored["actual_mode"] == "inference" and restored["accepting"]:
            break
        time.sleep(.02)
    assert restored["actual_mode"] == "inference" and restored["accepting"]
    call("/v1/chat/completions", {"model": "qwen4-auto", "messages": [{"role": "user", "content": "fixture restored"}],
                                "max_tokens": 8}, public=True)
    evidence = {
        "simulation": True, "physical_3060_contacted": False, "gpu_generation": False,
        "entrypoints": {k: info[k] for k in ("public_base", "control_base")},
        "job_id": job["job_id"], "transition_id": transition["transition_id"],
        "duplicate_job_same_id": True, "video_receipt": result.get("receipt"),
        "artifact_ref": result["artifact_ref"], "artifact_is_real_video": False,
        "restored_mode": restored["actual_mode"], "observations": observations,
    }
    (ROOT / "handoff/api-entrypoint-evidence.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    print(json.dumps({"passed": True, "job_id": job["job_id"], "observations": len(observations)}))
finally:
    stdout, stderr = child.communicate(timeout=20)
    if child.returncode:
        raise RuntimeError("Mock child failed: " + stderr[-2000:])
