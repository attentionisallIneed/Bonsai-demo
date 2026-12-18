"""A process-safe FIFO for ready shots sharing the project's H3 renderer."""
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import time
from urllib.error import URLError
import uuid


if os.name == "nt":
    import msvcrt
else:
    import fcntl


def _try_lock(file):
    file.seek(0)
    try:
        if os.name == "nt":
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
            return False
        raise
    return True


@contextmanager
def _mutex(path):
    # Closing the handle releases an OS lock, including on process termination.
    with path.open("a+b") as file:
        while not _try_lock(file):
            time.sleep(0.04)
        yield


def _directory(project_root):
    path = Path(project_root).resolve() / "output" / ".h3_scheduler"
    path.mkdir(parents=True, exist_ok=True)
    return path


def startup_lock(project_root):
    """Serialize the server availability re-check and launch, independent of shots."""
    return _mutex(_directory(project_root) / "startup.lock")


def run_lock(directory):
    """Let a second invocation of the same film re-read completed work after the first."""
    return _mutex(Path(directory) / ".executor.lock")


def _event(directory, name, **fields):
    record = {"event": name, "time_ns": time.time_ns(), **fields}
    with (directory / "events.jsonl").open("a", encoding="utf-8") as log:
        log.write(json.dumps(record, ensure_ascii=False) + "\n")


def _first_live_ticket(directory, own_ticket):
    # Called under queue.lock. Each ticket's byte lock distinguishes a slow
    # reviewer/client from a dead process without PID reuse or lease timeouts.
    for ticket in sorted(directory.glob("*.ticket")):
        if ticket == own_ticket:
            return True
        with ticket.open("r+b") as owner:
            if not _try_lock(owner):
                return False
        ticket.unlink()
        _event(directory, "abandoned", ticket=ticket.stem)
    raise RuntimeError(f"H3 scheduler ticket disappeared: {own_ticket}")


def _server_available(server, request, resume_prompt_id):
    queue = request(server, "/queue")
    active = queue["queue_running"] + queue["queue_pending"]
    return not active or (resume_prompt_id is not None and
                          all(row[1] == resume_prompt_id for row in active))


def _orphan_server_available(marker, server, request):
    if not marker.exists():
        return True
    previous = json.loads(marker.read_text(encoding="utf-8"))["server"]
    if previous == server:
        return True  # The caller checks this server directly, including resume.
    try:
        return _server_available(previous, request, None)
    except (ConnectionRefusedError, URLError) as exc:
        # A stopped old listener has no Comfy queue. Other networking failures
        # leave the old resource ambiguous and must remain visible to the caller.
        if isinstance(exc, ConnectionRefusedError) or isinstance(exc.reason, ConnectionRefusedError):
            return True
        raise


@dataclass(frozen=True)
class RenderSlot:
    ticket: str
    wait_seconds: float


@contextmanager
def render_slot(project_root, server, task, shot, *, request, resume_prompt_id=None,
                poll_seconds=0.5):
    """Call after inputs and review gates are ready. Hold across POST, history and cleanup.

    Adjacent graph requests and separate runs use the same local FIFO. Unmanaged
    ComfyUI jobs keep their place. On client death the next client checks the
    real server queue before using the freed local ticket. Submission identity
    and graph/output receipts belong to the caller and survive ticket release.
    """
    directory = _directory(project_root)
    guard = directory / "queue.lock"
    marker = directory / "active-server.json"
    server = str(server).rstrip("/")
    start = time.monotonic()
    with _mutex(guard):
        last = max(directory.glob("*.ticket"), default=None)
        sequence = int(last.name.split("-", 1)[0]) + 1 if last else 1
        ticket = directory / f"{sequence:020d}-{uuid.uuid4().hex}.ticket"
        owner = ticket.open("x+b")
        fields = dict(ticket=ticket.stem, task=str(task), shot=str(shot),
                      server=str(server), pid=os.getpid())
        try:
            if not _try_lock(owner):
                raise RuntimeError(f"New H3 ticket is already locked: {ticket}")
            _event(directory, "ready", **fields)
        except BaseException:
            owner.close()
            ticket.unlink(missing_ok=True)
            raise
    acquired = completed = False
    try:
        while True:
            with _mutex(guard):
                first = _first_live_ticket(directory, ticket)
            # Network I/O runs outside queue.lock so other ready jobs can enroll.
            if (first and _orphan_server_available(marker, server, request)
                    and _server_available(server, request, resume_prompt_id)):
                break
            time.sleep(poll_seconds)
        wait_seconds = time.monotonic() - start
        with _mutex(guard):
            # If this client dies or times out, its already submitted graph can
            # outlive it. A caller on an explicitly different port must also wait.
            temp = marker.with_suffix(".tmp")
            temp.write_text(json.dumps(fields), encoding="utf-8")
            os.replace(temp, marker)
            _event(directory, "acquired", wait_seconds=wait_seconds, **fields)
        acquired = True
        yield RenderSlot(ticket.stem, wait_seconds)
        completed = True
    finally:
        with _mutex(guard):
            owner.close()
            ticket.unlink(missing_ok=True)
            if completed:
                marker.unlink(missing_ok=True)
            _event(directory, "released" if acquired else "cancelled", completed=completed, **fields)


def recover_prompt(server, request, token):
    """Find an attempted submission on ComfyUI, including legacy server-issued IDs.

    Absence is ambiguous after a lost POST response. Callers retain the original
    submission receipt until the outcome is known instead of generating again.
    """
    def matches(row):
        if not row or len(row) < 2:
            return False
        metadata = row[3] if len(row) > 3 and isinstance(row[3], dict) else {}
        return row[1] == token or token in (metadata.get("client_id"), metadata.get("motion_workflow_token"))

    queue = request(server, "/queue")
    for row in queue["queue_running"] + queue["queue_pending"]:
        if matches(row):
            return row[1]
    if token in request(server, "/history/" + token):
        return token
    for pid, record in request(server, "/history?max_items=200").items():
        if matches(record.get("prompt")):
            return pid
    return None
