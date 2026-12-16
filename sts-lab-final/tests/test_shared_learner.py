import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from lab import run_eval_shards
from single_gpu import training_config


class SharedLearner(unittest.TestCase):
    def test_rank_assignment_and_single_device_continuation(self):
        config = {'actors': 6, 'envs_per_actor': 16, 'boss_act_probs': [.24, .32, .44]}
        parent = {'config': config, 'total_steps': 195170871}
        proposal = {'gpu_uuid': 'learner', 'actor_gpu_uuids': ['left', 'right'], 'training_seed': 907}
        result = training_config(parent, proposal, 'block4', 'run', 80000000)
        self.assertEqual(result['actor_devices'].split(','), ['cuda:1', 'cuda:2'] * 3)
        self.assertEqual(result['learner_device'], 'cuda:0')
        self.assertEqual((result['total_steps'], result['seed']), (275170871, 910))
        parent['config'] = result
        single = training_config(parent, {'gpu_uuid': 'learner'}, 'block1', 'single', 1)
        self.assertNotIn('actor_devices', single)
        self.assertEqual(single['actor_device'], 'cuda:0')

    def test_shards_use_distinct_devices_and_export_all_seeds_and_replays(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worker = root / 'worker.py'
            worker.write_text("""
import argparse, json, os
from pathlib import Path
p = argparse.ArgumentParser()
for flag in ['--out', '--device', '--shard']:
    p.add_argument(flag)
a = p.parse_args()
i, n = map(int, a.shard.split('/'))
folder = Path(a.out)
with (folder / f'runs_s{i}.jsonl').open('a') as f:
    for seed in range(i, 11, n):
        f.write(json.dumps([seed, os.environ['CUDA_VISIBLE_DEVICES'], a.device]) + '\\n')
        (folder / 'A10/replays' / str(seed)).touch()
""")
            out = root / 'eval'
            cards = ['learner', 'left', 'right']
            run_eval_shards([sys.executable, worker], out, cards, os.environ)
            results = [json.loads(line) for f in out.glob('runs_s*.jsonl') for line in f.read_text().splitlines()]
            self.assertEqual(sorted(results), [[i, cards[i % 3], 'cuda:0'] for i in range(11)])
            self.assertEqual(len(list((out / 'A10/replays').iterdir())), 11)
