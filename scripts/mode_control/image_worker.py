"""Embed the installed Imagen ComfyUI in its own interpreter and GPU process."""
from pathlib import Path
import sys
import time
from time import monotonic
import uuid

import psutil

if __package__:
    from .h3 import read_json, write_json
    from .h3_worker import Admission, run_server
    from .image import PORT, comfy_args
else:
    from h3 import read_json, write_json
    from h3_worker import Admission, run_server
    from image import PORT, comfy_args


class ImageAdmission(Admission):
    """Keep the result available while Imagen polls history and fetches /view."""
    grace = 2.5

    def __init__(self, queue):
        super().__init__(queue)
        self.fetches = 0
        self.protect_until = 0

    async def handle(self, request, handler):
        path = request.path.removeprefix("/api/")
        if not path.startswith("/"):
            path = "/" + path
        fetching = request.method == "GET" and (path == "/view" or path.startswith("/history/"))
        submitting = request.method == "POST" and path == "/prompt"
        if fetching:
            with self.queue.mutex:
                self.fetches += 1
        try:
            return await super().handle(request, handler)
        finally:
            with self.queue.mutex:
                if fetching:
                    self.fetches -= 1
                if fetching or submitting:
                    self.protect_until = monotonic() + self.grace

    def count(self):
        with self.queue.mutex:
            active = super().count() + self.fetches
            if active:
                self.protect_until = monotonic() + self.grace
                return active
            # Count a single pending retrieval, without extending the grace on /queue probes.
            return int(monotonic() < self.protect_until)


def serve(state, project, argv):
    if argv != comfy_args(project):
        raise RuntimeError("Unexpected Imagen arguments")
    proc = psutil.Process()
    identity = dict(pid=proc.pid, born=proc.create_time(), session=uuid.uuid4().hex)
    status = state / "image-status.json"
    write_json(status, dict(identity, ready=False, updated=time.time()))

    # ComfyUI parses flags during import. Keep its server.py ahead of our own.
    sys.argv = argv
    sys.path.insert(0, str(project / ".runtime/ComfyUI"))
    import comfy.options
    comfy.options.enable_args_parsing()
    import cuda_malloc
    import main
    main.cuda_malloc = cuda_malloc
    loop, server, _ = main.start_comfyui()
    try:
        from comfy.samplers import KSAMPLER
        if (not getattr(KSAMPLER.sample, "_imagen_h3_cooling", False)
                or "MiniMaxH3ImageConditioning" not in main.nodes.NODE_CLASS_MAPPINGS):
            raise RuntimeError("Imagen H3 conditioning or cooling extension failed to initialize")
        loop.run_until_complete(run_server(server, state, identity, prefix="image", port=PORT,
                                           gate_factory=ImageAdmission))
    finally:
        main.app.agent_host.stop()
        server.asset_manager.shutdown()
        loop.close()
    report = read_json(status)
    if report.get("session") == identity["session"] and report.get("ready") is False and report.get("ok"):
        write_json(status, dict(report, clean_exit=True))


if __name__ == "__main__":
    serve(Path(sys.argv[1]), Path.cwd().resolve().parents[1], sys.argv[2:])
