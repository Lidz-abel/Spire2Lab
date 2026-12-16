"""Replay the recorded round-3 stuck episode, without a model or training."""
import hashlib
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
settings = json.loads((ROOT / 'artifacts/local-runtime.json').read_text())
os.environ['STSLAB_DOTNET'] = settings['dotnet']
os.environ['STS2_GAME_DIR'] = settings['game_dir']
sys.path.insert(0, str(ROOT / 'runtime/alphadefect-v0.114.0/python'))
from sts2env.env import Sts2Env
from sts2env.protocol import parse


def main():
    source = ROOT / 'runs/a10-round3-control/stuck.jsonl'
    case = json.loads(source.read_text())
    out = ROOT / 'artifacts/a10-round3/stuck-replay'
    out.mkdir(exist_ok=False)
    report = {'source': str(source), 'source_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
              'scope': 'fresh engine with recorded reset/actions; no optimizer or policy',
              'trace': [], 'same_map_count': 0, 'outcome': 'pending'}
    previous = None
    with (out / 'engine.log').open('w') as log, Sts2Env(log=log) as env:
        env._proc.send({**case['req'], 'labels': True})
        obs = parse(env._proc.recv())
        for i, action in enumerate(case['actions']):
            if obs.done or not 0 <= action < obs.num_actions:
                report.update(outcome='diverged_or_terminated', step=i, done=obs.done,
                              num_actions=obs.num_actions, recorded_action=action)
                break
            key = (obs.act, obs.floor, obs.decision.name, tuple(obs.labels))
            report['same_map_count'] = report['same_map_count'] + 1 if key == previous and key[2] == 'MAP' else 0
            previous = key
            entry = {'step': i, 'floor': obs.floor, 'decision': obs.decision.name,
                     'action': action, 'label': obs.labels[action] if obs.labels else None,
                     'labels': obs.labels}
            report['trace'].append(entry)
            report['trace'] = report['trace'][-40:]
            if report['same_map_count'] >= 30:
                report.update(outcome='repeated_map_reproduced', step=i,
                              note='Same location and labels for 31 frames; inspect rule/host cause before attributing to policy.')
                (out / 'player.json').write_text(json.dumps(env.player(), ensure_ascii=False, indent=2))
                break
            obs = env.step(action)
        else:
            report.update(outcome='all_recorded_actions_consumed', step=len(case['actions']))
    (out / 'audit.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps({k:v for k,v in report.items() if k != 'trace'}, ensure_ascii=False))


if __name__ == '__main__':
    main()
