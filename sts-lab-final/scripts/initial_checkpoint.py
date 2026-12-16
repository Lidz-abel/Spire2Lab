"""Reconstruct seed-matched random initialization for a before-training evaluation.

Run only after the actual scratch trainer has started, so its empty-directory gate
is preserved. This writes initial.pt, never latest.pt or actor weights.
"""
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
os.environ['STSLAB_DOTNET'] = json.loads((ROOT/'artifacts/local-runtime.json').read_text())['dotnet']
sys.path.insert(0, str(ROOT/'runtime/alphadefect-v0.114.0/python'))
import torch
from sts2rl.model import ModelConfig, PolicyValueNet
from sts2rl.catalog import Catalog
from sts2rl.content import CATALOG_VERSION

run = ROOT/'runs/ironclad-start'
cfg = json.loads((run/'config.json').read_text())
events = [json.loads(s) for s in (run/'config-history.jsonl').read_text().splitlines()]
assert len(events) == 1 and not events[0]['resume'] and events[0]['total_steps'] == 0
assert (run/'log.jsonl').stat().st_size > 0
out = run/'initial.pt'
assert not out.exists(), 'Preserve existing initialization evidence'
torch.set_num_threads(cfg['learner_threads'])
torch.manual_seed(cfg['seed'])
net = PolicyValueNet(ModelConfig(**cfg['model']))
torch.save({'version':0, 'total_steps':0, 'progress':cfg['progress_init'],
            'obs_format':29, 'state':net.state_dict(), 'config':cfg,
            'vocab_n':Catalog().vocab_size, 'content_names':list(net.content_names),
            'catalog_version':CATALOG_VERSION,
            'provenance':'Reconstructed from trainer seed and identical model constructor; no optimizer updates'}, out)
print(out)
