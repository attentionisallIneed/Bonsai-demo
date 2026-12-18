"""Submit one reviewed H3 graph and retain its receipt across client restarts."""
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import time
from urllib.error import HTTPError
import uuid

from filelock import FileLock

from ..h3_scheduler import recover_prompt, render_slot
from .core import read, write


def graph_digest(graph):
    return hashlib.sha256(json.dumps(graph, sort_keys=True).encode()).hexdigest()


def scheduler_transport_upgrade(previous, current):
    """Recognize only the reviewed FIFO migration, including LF and Windows CRLF checkouts."""
    old = previous.get('code', {}).get('pipeline.py')
    new = current.get('code', {}).get('pipeline.py')
    # Existing manifests hash the entire client, including its HTTP loop. Pin
    # both revisions so a later change to rendering or editing cannot use this
    # exception. The model and every other dependency must still match exactly.
    if old not in {
        '069f2a1d7032ddbb2a8661a5b02f0b64cafc764d3a991a7abc4d0ca48c369c5b',
        'b0592fbbe4c5833297d58d95ac314082c5dffbfc95e7c6f8bed6ab4d4d94777e',
    } or new not in {
        '402473d380d164c53668fa7aaa469d50eef7d1b54744c39e1e634e32587dc212',
        '3b975eaae7a9b4cb07ea72857c487b8aa29db5f8bc3cd1a30214c2d03e2e14f5',
    }:
        return False
    return current == {**previous, 'code': {**previous['code'], 'pipeline.py': new}}


def saved_prompt(receipt, digest, server, request):
    saved = read(receipt)
    # Older FaceRefine receipts contain just ComfyUI's response.
    if saved.get('graph_hash', digest) != digest:
        raise ValueError('Submitted graph changed; use a new candidate')
    if saved.get('server', server).rstrip('/') != server.rstrip('/'):
        raise ValueError('This prompt was submitted to a different H3 server')
    pid = saved.get('prompt_id')
    if not pid and saved.get('token'):
        pid = recover_prompt(server, request, saved['token'])
        if pid:
            write(receipt, dict(saved, prompt_id=pid, state='submitted'))
    if not pid:
        raise RuntimeError('Submission outcome unknown; inspect queue/history and submission.json before resuming')
    return pid


def wait_for_history(server, request, pid, timeout):
    deadline = time.monotonic() + timeout
    check_queue = True
    while True:
        history = request(server, '/history/' + pid)
        if pid in history:
            return history[pid]
        if check_queue:
            queue = request(server, '/queue')
            active = {str(row[1]) for key in ('queue_running', 'queue_pending') for row in queue[key]}
            if pid not in active:
                history = request(server, '/history/' + pid)
                if pid in history:
                    return history[pid]
                raise RuntimeError(f'Prompt {pid} is absent from H3 queue and history; preserve its receipt for recovery')
            check_queue = False
        if time.monotonic() >= deadline:
            raise TimeoutError(f'Prompt {pid} is still pending; resume with the same submission receipt')
        time.sleep(1)


def run_prompt(graph, folder, server, timeout, *, project_root, request, source=None):
    """Return (prompt_id, terminal history). Planning and postprocessing run outside the slot."""
    folder = Path(folder).resolve()
    receipt = folder / 'submission.json'
    digest = graph_digest(graph)
    run_root = Path(project_root) / 'output' / 'film_runs'
    task_path = Path(source).resolve() if source else folder
    task = next((p for p in (task_path, *task_path.parents) if p.parent == run_root), folder)
    shot = folder.relative_to(task).as_posix() if folder != task and folder.is_relative_to(task) else folder.name

    # A recovered prompt is already in ComfyUI. Reading its history neither
    # uses the GPU nor needs to queue behind other ready shots.
    with FileLock(str(folder / '.submission.lock')):
        pid = saved_prompt(receipt, digest, server, request) if receipt.exists() else None
        guard = nullcontext() if pid else render_slot(project_root, server, str(task), shot, request=request)
        with guard:
            if not pid:
                token = str(uuid.uuid4())
                pending = dict(token=token, graph_hash=digest, server=server, state='submitting')
                write(receipt, pending)
                try:
                    reply = request(server, '/prompt', {'prompt': graph, 'client_id': token, 'prompt_id': token,
                                                        'extra_data': {'motion_workflow_token': token}})
                except Exception as exc:
                    error = exc if isinstance(exc, HTTPError) else exc.__cause__
                    if isinstance(error, HTTPError) and error.code == 400:
                        # ComfyUI rejected validation before queuing any work.
                        write(folder / f'rejected-{token}.json', dict(pending, state='rejected', error=str(exc)))
                        receipt.unlink()
                    else:
                        write(receipt, {**pending, 'error': str(exc)})
                    raise
                pid = reply['prompt_id']
                write(receipt, {**pending, **reply, 'state': 'submitted'})
            print(json.dumps({'stage': str(folder), 'prompt_id': pid}), flush=True)
            history_file = folder / 'history.json'
            if history_file.exists():
                history = read(history_file)
                if history['prompt'][1] != pid:
                    raise ValueError('Saved H3 history belongs to a different prompt')
            else:
                history = wait_for_history(server, request, pid, timeout)
                write(history_file, history)
    if history['status']['status_str'] != 'success':
        raise RuntimeError(str(history['status']))
    return pid, history
