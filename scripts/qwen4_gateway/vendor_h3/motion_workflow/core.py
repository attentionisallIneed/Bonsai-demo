"""Small, dependency-free task and media primitives. No GPU imports."""
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / 'h3-tensorfold-deploy'


def default_server():
    config = ROOT / 'integrations/h3_runtime.json'
    return read(config)['default_server'] if config.is_file() else 'http://127.0.0.1:8192'


SWAP = {'repo': 'akatz-ai/MiniMax-H3-Character-Swap-LoRA',
        'revision': '96ea3407b230b6f7df71c58c70e31df96bd7e533',
        'file': 'h3_character_swap_v1.5.safetensors', 'bytes': 155110792,
        'sha256': '8f2c3c3eba161df8d0c6099598b4730f641f5ce01e04cd16d2427cff8a35218f'}


def sha(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for b in iter(lambda: f.read(4 * 1024 * 1024), b''): h.update(b)
    return h.hexdigest()


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8-sig'))


def write(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temp, path)


def record(path):
    path = Path(path).resolve()
    if not path.is_file(): raise FileNotFoundError(path)
    return {'path': str(path), 'bytes': path.stat().st_size, 'sha256': sha(path)}


def verify(row):
    if record(row['path']) != row: raise ValueError('Input changed: ' + row['path'])
    return Path(row['path'])


def command(args):
    p = subprocess.run(list(map(str, args)), capture_output=True, text=True, encoding='utf-8', errors='replace')
    if p.returncode: raise RuntimeError(p.stderr[-6000:] or p.stdout[-6000:])
    return p.stdout


def probe(path):
    d = json.loads(command(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', path]))
    videos = [s for s in d['streams'] if s['codec_type'] == 'video']
    if len(videos) != 1: raise ValueError('Expected exactly one video stream: ' + str(path))
    duration = float(videos[0].get('duration', d['format'].get('duration', 0)))
    if not math.isfinite(duration) or duration <= 0: raise ValueError('Invalid duration')
    return {'duration': duration, 'width': videos[0]['width'], 'height': videos[0]['height'],
            'audio': any(s['codec_type'] == 'audio' for s in d['streams'])}


def request(server, path, data=None):
    req = urllib.request.Request(server.rstrip('/') + path,
        data=json.dumps(data).encode() if data is not None else None, headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r: return json.load(r)
    except urllib.error.HTTPError as e: raise RuntimeError(e.read().decode(errors='replace')) from e


def grid(n):
    return max(5, 5 + 17 * math.ceil((n - 5) / 17))


def black_restore_filter(indices, fps=24):
    intervals = '+'.join(f'between(T,{i/fps-1e-6:.9f},{(i+1)/fps-1e-6:.9f})' for i in indices)
    return "[0:v]format=yuv420p[g];[1:v]format=yuv420p[s];[g][s]blend=all_expr='if("+intervals+",B,A)':shortest=1[v]"


def chunks(seconds, maximum=120):
    """Nonoverlapping source intervals. No looping or whole-video retiming."""
    count = math.ceil(seconds * 24 - 1e-7)
    return [{'index': i // maximum, 'start_frame': i, 'frames': min(maximum, count-i),
             'model_frames': grid(min(maximum, count-i))} for i in range(0, count, maximum)]


def character(name):
    from manage_character_library import read_library, resolve, checked_assets
    c = resolve(read_library(), name)
    refs = {r['id']: r for r in checked_assets(c)}
    chosen = [refs[k] for k in c['default_reference_asset_ids']]
    if len(chosen) != 1: raise ValueError('Select a single default identity reference explicitly')
    return {'id': c['id'], 'name': c['name'], 'reference_asset_id': chosen[0]['id'],
            'inspection': chosen[0]['inspection'], 'reference': record(chosen[0]['source'])}


def normalize(source, output, start, count, width, height):
    """Pad only the native frame-grid tail; caller trims it from delivery."""
    output = Path(output)
    if output.exists(): raise FileExistsError(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    command(['ffmpeg', '-nostdin', '-v', 'error', '-n', '-ss', f'{start:.12f}', '-i', source,
        '-an', '-vf', f'fps=24,scale={width}:{height}:force_original_aspect_ratio=decrease,'
        f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,tpad=stop_mode=clone:stop_duration=1',
        '-frames:v', count, '-c:v', 'libx264', '-crf', '16', '-pix_fmt', 'yuv420p', output])


def model_root():
    p = DEPLOY / 'model_directory.txt'
    return Path(p.read_text(encoding='utf-8-sig').strip()) if p.exists() else DEPLOY / 'models'


def check_swap():
    p = model_root() / 'loras' / SWAP['file']
    if not p.is_file() or p.stat().st_size != SWAP['bytes'] or sha(p) != SWAP['sha256']:
        raise ValueError('Missing/corrupt Character Swap V1.5; run setup --download-swap')
    return record(p)
