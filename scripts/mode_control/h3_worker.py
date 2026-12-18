"""H3 environment entrypoints. Never expose mode commands as ComfyUI routes."""
import asyncio
from contextvars import ContextVar
import http.client
import json
from pathlib import Path
import sys
import time
import uuid

import psutil

if __package__:
    from .h3 import SERVER, read_json, write_json
else:  # Executed with the dedicated H3 interpreter.
    from h3 import SERVER, read_json, write_json


class Admission:
    """Close the web admission point and the underlying queue under one lock."""
    def __init__(self, queue):
        self.queue = queue
        self.accepting = True
        self.pending = set()
        admitted = ContextVar("admitted", default=None)
        original_put = queue.put

        def put(item):
            with queue.mutex:
                if not self.accepting and admitted.get() not in self.pending:
                    raise RuntimeError("H3 admission paused")
                return original_put(item)
        self.admitted = admitted
        queue.put = put

    async def handle(self, request, handler):
        if request.method in {"GET", "HEAD", "OPTIONS"}:
            return await handler(request)
        with self.queue.mutex:
            if not self.accepting:
                from aiohttp import web
                raise web.HTTPServiceUnavailable(text="H3 admission paused", headers={"Retry-After": "5"})
            admission = object()
            self.pending.add(admission)
        token = self.admitted.set(admission)
        try:
            return await handler(request)
        finally:
            self.admitted.reset(token)
            with self.queue.mutex:
                self.pending.remove(admission)

    def count(self):
        with self.queue.mutex:
            return len(self.pending) + self.queue.get_tasks_remaining()

    def apply(self, action):
        with self.queue.mutex:
            if action == "stop":
                return not self.accepting and self.count() == 0
            if action not in {"admit", "freeze"}:
                return False
            self.accepting = action == "admit"
            return True


async def monitor(state, identity, gate, *, prefix="h3"):
    ack, ok, prior, last = None, False, None, 0
    stop = False
    while True:
        command = read_json(state / f"{prefix}-command.json")
        if (not stop and command.get("session") == identity["session"] and command.get("id") != ack
                and type(command.get("expires")) in (int, float)
                and time.time() < command.get("expires", 0) <= time.time() + 7):
            ack = command["id"]
            ok = gate.apply(command.get("action"))
            stop = ok and command["action"] == "stop"
        report = dict(identity, ack=ack, ok=ok, ready=not stop,
                      accepting=gate.accepting, in_flight=gate.count())
        if report != prior or time.monotonic() - last > 1:
            try:
                write_json(state / f"{prefix}-status.json", dict(report, updated=time.time()))
            except OSError:
                # A disk or sharing failure must never tear down a running job.
                await asyncio.sleep(0.25)
                continue
            prior, last = report, time.monotonic()
            if stop:
                return
        await asyncio.sleep(0.2)


async def run_server(server, state, identity, *, prefix="h3", port=8192, gate_factory=Admission):
    from aiohttp import web

    gate = gate_factory(server.prompt_queue)

    @web.middleware
    async def admission(request, handler):
        return await gate.handle(request, handler)

    server.app.middlewares.insert(0, admission)
    await server.setup()
    runner = web.AppRunner(server.app, access_log=None, shutdown_timeout=5)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    server.address, server.port = "127.0.0.1", port
    publisher = asyncio.create_task(server.publish_loop())
    try:
        await monitor(state, identity, gate, prefix=prefix)
    finally:
        await runner.cleanup()
        publisher.cancel()
        await asyncio.gather(publisher, return_exceptions=True)
        await server.client_session.close()


def serve(deploy, state):
    proc = psutil.Process()
    identity = dict(pid=proc.pid, born=proc.create_time(), session=uuid.uuid4().hex)
    write_json(state / "h3-status.json", dict(identity, ready=False, updated=time.time()))
    project = deploy.parent
    config = read_json(project / "integrations/h3_runtime.json")
    sys.path.insert(0, str(deploy / "ComfyUI"))
    sys.argv = [str(deploy / "ComfyUI/main.py"), "--listen", "127.0.0.1", "--port", "8192",
                "--disable-auto-launch", "--extra-model-paths-config", "extra_model_paths.yaml",
                "facerefine_paths.yaml", "--output-directory", str(project / "output"),
                "--input-directory", "input", "--user-directory", "user", "--temp-directory", "temp",
                "--database-url", "sqlite:///:memory:", "--reserve-vram", "2", "--disable-pinned-memory",
                "--fast-disk", "--use-ck-attention", "--cache-classic"]
    if config.get("disable_comfy_compiler"):
        sys.argv.append("--disable-comfy-compiler")
    # Use the installed embedding API. cuda_malloc normally runs in main's
    # __main__ block, before any torch imports.
    import comfy.options
    comfy.options.enable_args_parsing()
    import cuda_malloc
    import main
    main.cuda_malloc = cuda_malloc
    loop, server, _ = main.start_comfyui()
    try:
        loop.run_until_complete(run_server(server, state, identity))
    finally:
        server.asset_manager.shutdown()
        loop.close()
    report = read_json(state / "h3-status.json")
    if report.get("session") == identity["session"] and report.get("ready") is False:
        write_json(state / "h3-status.json", dict(report, clean_exit=True))


def request(server, path, body=None):
    # The shared scheduler may see a marker left by another workflow. Do not
    # let a marker, system proxy or redirect change this worker's destination.
    if server != SERVER or not path.startswith("/") or (body is not None and path != "/prompt"):
        raise RuntimeError("Unrecognized H3 endpoint")
    connection = http.client.HTTPConnection("127.0.0.1", 8192, timeout=45)
    try:
        payload = json.dumps(body).encode() if body is not None else None
        connection.request("POST" if payload else "GET", path, payload, {"Content-Type": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(f"H3 HTTP {response.status}")
        return json.load(response)
    finally:
        connection.close()


def prepare(workflow, prompt, job_id):
    nodes = {node["type"]: node for node in workflow["nodes"]}
    nodes["MiniMaxH3ImageToVideo"]["widgets_values"][:3] = [prompt, 1344, 768]
    nodes["PrimitiveFloat"]["widgets_values"][0] = 2.0
    nodes["SaveVideo"]["widgets_values"] = ["mode-control/" + job_id + "/clip", "mp4", "h264"]
    return workflow


def artifact(project, history, save_id, job_id):
    output = (project / "output").resolve()
    target = output / "mode-control" / job_id
    files = history["outputs"][save_id]
    for kind in ("images", "videos", "gifs", "video"):
        for item in files.get(kind, []):
            if isinstance(item, dict) and item.get("type") == "output":
                path = (output / item.get("subfolder", "") / item["filename"]).resolve()
                if path.parent == target and path.suffix.lower() == ".mp4" and path.is_file() and path.stat().st_size:
                    return path.relative_to(output).as_posix()
    raise RuntimeError("No completed MP4 under this job's output folder")


def submit(deploy, state, job_id):
    project = deploy.parent
    sys.path[:0] = [str(project), str(deploy / "tools")]
    from motion_workflow.submission import run_prompt
    from workflow_api import to_api

    folder = state / "h3-jobs" / job_id
    workflow = read_json(deploy / "H3_UltraFast_T2V.json")
    prompt = sys.stdin.buffer.read().decode("utf-8")
    graph = to_api(prepare(workflow, prompt, job_id), request(SERVER, "/object_info"))
    save_id, = [k for k, node in graph.items() if node["class_type"] == "SaveVideo"]
    receipt, history = run_prompt(graph, folder, SERVER, 7200, project_root=project, request=request)
    write_json(folder / "result.json", {"receipt": receipt, "artifact_ref": artifact(project, history, save_id, job_id)})


if __name__ == "__main__":
    operation, state_path, *rest = sys.argv[1:]
    if operation == "serve":
        serve(Path.cwd(), Path(state_path))
    elif operation == "submit":
        submit(Path.cwd(), Path(state_path), *rest)
