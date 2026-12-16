"""Paired old/new engine replay regression; no inference or training."""
import argparse
from collections import Counter
import gzip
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
from sts2env.env import Sts2Env, DEFAULT_DLL
from sts2env.protocol import parse


def ask(env, req):
    env._proc.send(req)
    return env._proc.recv()


def normalized(frame):
    frame = bytearray(frame)
    frame[14*4:15*4] = b'\0'*4  # cumulative unknown-key counter, not game state
    return frame


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--before', type=Path, required=True)
    ap.add_argument('--out', type=Path, required=True)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    report = {'scope': 'paired frozen-action native headless regression, not a win-rate estimate',
              'before_dll_sha256': hashlib.sha256(args.before.read_bytes()).hexdigest(),
              'after_dll_sha256': hashlib.sha256(DEFAULT_DLL.read_bytes()).hexdigest(),
              'cases': [], 'decision_frames': dict(), 'passed': False}
    counts = Counter()
    def equal(a, b, label):
        if normalized(a) != normalized(b):
            (args.out/'mismatch-before.bin').write_bytes(a)
            (args.out/'mismatch-after.bin').write_bytes(b)
            raise AssertionError('Unexpected frame difference: '+label)
        counts[parse(b).decision.name] += 1

    with (args.out/'before.log').open('w') as old_log, (args.out/'after.log').open('w') as new_log, \
            Sts2Env(dll=args.before, log=old_log) as old, Sts2Env(log=new_log) as new:
        case = json.loads((ROOT/'runs/a10-round3-control/stuck.jsonl').read_text())
        req = {**case['req'], 'labels': True}
        a, b = ask(old, req), ask(new, req)
        for i, action in enumerate(case['actions'][:338]):
            equal(a, b, f'original step {i}')
            if i == 337:
                snap = new.snapshot(0)
                report['snapshot_objects'] = snap.get('objects')
            a = ask(old, {'op':'step','action':action})
            b = ask(new, {'op':'step','action':action})
        before, after = parse(a), parse(b)
        assert before.decision.name == 'MAP' and not before.done
        assert after.done and not after.victory and not after.stuck and after.hp == 3
        assert after.floor == before.floor == 25
        report['cases'].append({'name':'original_feed_loss', 'passed':True,
                               'decisions':338,'old':before.decision.name,'new':after.decision.name,'hp':after.hp})
        restored = new.restore(0)
        assert not restored.done and restored.decision.name == 'COMBAT' and restored.hp == 4
        terminal = new.step(case['actions'][337])
        assert terminal.done and not terminal.victory and not terminal.stuck
        report['cases'].append({'name':'snapshot_restores_outcome_then_replays_loss','passed':True})

        selected = []
        for arm in ('control','late_boss'):
            folder = ROOT / f'artifacts/eval-a10-round3-{arm}-final'
            rows = [json.loads(s) for f in sorted(folder.glob('runs_s*.jsonl')) for s in f.read_text().splitlines()]
            picks = rows[:2] + [next(r for r in rows if r['act'] >= 2)]
            if any(r['win'] for r in rows): picks.append(next(r for r in rows if r['win']))
            for r in picks:
                if (arm,r['seed']) not in {(a,x['seed']) for a,_,x in selected}:
                    selected.append((arm,folder,r))
        for arm, folder, row in selected:
            replay = folder/'A10/replays'/f"v{row['version']}_{row['seed']}.jsonl.gz"
            with gzip.open(replay,'rt') as f:
                header=json.loads(next(f)); frames=[json.loads(line) for line in f if line.strip()]
            assert len(frames)==header['steps']
            req={'op':'reset','mode':'run','character':'IRONCLAD','ascension':10,'seed':row['seed'],
                 'labels':True,'snapshots':True,'route_summary':True,'obs_format':29,
                 'loop_cut':True,'stall_turns':20,'future_content':True}
            a,b=ask(old,req),ask(new,req)
            for i, frame in enumerate(frames):
                equal(a,b,f'{arm}/{row["seed"]}/{i}')
                obs=parse(b)
                assert not obs.done and int(obs.decision)==frame['d'] and frame['a']<obs.num_actions
                a=ask(old,{'op':'step','action':frame['a']})
                b=ask(new,{'op':'step','action':frame['a']})
            equal(a,b,f'{row["seed"]}/terminal')
            terminal=parse(b)
            assert terminal.done and not terminal.stuck and terminal.victory==bool(row['win'])
            report['cases'].append({'name':f'{arm}/{row["seed"]}', 'passed':True,
                                    'steps':len(frames),'win':terminal.victory,'floor':terminal.floor})
            print(json.dumps(report['cases'][-1]),flush=True)
    report.update(passed=True,decision_frames=dict(counts),paired_frames=sum(counts.values()))
    (args.out/'audit.json').write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps({'passed':True,'cases':len(report['cases']),'paired_frames':report['paired_frames']}))


if __name__ == '__main__':
    main()
