"""Apply the reviewed native-outcome adapter to the exact pinned runtime file."""
import hashlib
import json
from pathlib import Path
import subprocess


def apply_engine_fixes(runtime: Path):
    patches = Path(__file__).resolve().parents[1] / 'patches'
    meta = json.loads((patches / 'native-combat-outcome-v0.114.0.json').read_text())
    patch = patches / 'native-combat-outcome-v0.114.0.patch'
    target = runtime / meta['file']
    digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    if digest(patch) != meta['patch_sha256']:
        raise ValueError('Engine patch differs from its reviewed manifest')
    current = digest(target)
    if current == meta['after_sha256']:
        return meta
    if current != meta['before_sha256']:
        raise ValueError('Unknown RunSession source; refusing to overwrite local changes')
    command = ['patch', '--batch', '--forward', '-p1', '-i', str(patch)]
    subprocess.run(command + ['--dry-run'], cwd=runtime, check=True, capture_output=True)
    subprocess.run(command, cwd=runtime, check=True, capture_output=True)
    if digest(target) != meta['after_sha256']:
        raise ValueError('Applied engine patch hash mismatch')
    return meta
