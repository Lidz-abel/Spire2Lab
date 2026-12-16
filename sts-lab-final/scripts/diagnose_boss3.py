"""Cross-policy diagnostic on the same frozen Act-3 boss-chain snapshots.

Uses upstream evaluator and real headless engine. These are combat transplants,
not independent full-run A10 victories. No optimizer, training or rewards changed.
"""
import json
import os
from pathlib import Path
import sys
import threading
import time
from collections import defaultdict

from lab import ROOT, RUNTIME, require_engine, write_json
from long_run import sha


def main():
    settings = json.loads((ROOT/'artifacts/local-runtime.json').read_text())
    require_engine(settings)
    os.environ['STSLAB_DOTNET'] = settings['dotnet']
    os.environ['STS2_GAME_DIR'] = settings['game_dir']
    sys.path.insert(0,str(RUNTIME/'python'))
    import torch
    from sts2rl.actor import MODE_COMBAT, MODE_RUN
    from sts2rl.model import ModelConfig, PolicyValueNet, load_state
    from sts2rl.evaluator import play
    torch.set_num_threads(2)
    out = ROOT/'artifacts/a10-round2/boss3-cross-policy'
    if out.exists():
        raise ValueError('Diagnostic directory exists; do not overwrite')
    out.mkdir()
    items = []
    for source in ['control','boss']:
        folder = ROOT/'artifacts'/f'eval-a10-round2-{source}-final'
        runs = sorted([json.loads(line) for p in folder.glob('runs_s*.jsonl') for line in p.read_text().splitlines()],key=lambda r:r['seed'])
        for r in runs:
            b = r.get('boss3')
            if not b:
                continue
            snap = json.loads(b['snap'])
            assert snap['character_id']=='CHARACTER.IRONCLAD'
            # Explicitly exclude saved RNG to make each diagnostic reseed effective.
            assert snap.get('rng') is None
            for repeat in range(3):
                idx = len(items)
                items.append({'id':idx,'source':source,'source_seed':r['seed'],'repeat':repeat,
                    'spec':{'character':'IRONCLAD','ascension':10,'seed':f'R2_B3_DIAG_{idx:04d}',
                            'act':2,'room':'Boss','encounter':b['encounter'],'next_encounter':b['next_encounter'],
                            'player_snapshot':b['snap']}})
    write_json(out/'exam.json',{'scope':'diagnostic transplants; three reseeds per snapshot, clustered samples', 'items':items})
    results = {}
    for policy in ['control','boss']:
        checkpoint = ROOT/'artifacts'/f'eval-a10-round2-{policy}-final/checkpoint.pt'
        blob = torch.load(checkpoint,map_location='cpu',weights_only=False)
        net = PolicyValueNet(ModelConfig(**blob['config']['model'])).eval().to('cuda:2')
        load_state(net,blob['state'])
        tasks=iter(items)
        def next_task():
            item=next(tasks,None)
            if item is None:return None
            return {'mode':'combat','spec':item['spec'],'tag':item['id'],
                    'obs_format':29,'loop_cut':True,'stall_turns':20},MODE_COMBAT,'exam'
        dest=out/policy;dest.mkdir()
        started=time.time()
        with (dest/'results.jsonl').open('w') as f:
            def record(r):
                f.write(json.dumps(r,ensure_ascii=False)+'\n');f.flush()
            res=play(net,'cuda:2',next_task,8,threading.Event(),None,{'exam':3000},
                     str(dest/'loops.txt'),blob['version'],policy={'mode_as':MODE_RUN},
                     on_result=record,time_cap=300)
        assert len(res)==len(items) and len({r['tag'] for r in res})==len(items)
        assert not any(r['stuck'] for r in res)
        by=defaultdict(lambda:{'n':0,'chain_wins':0,'first_boss_wins':0})
        for r in res:
            source=items[r['tag']]['source'];g=by[source]
            g['n']+=1;g['chain_wins']+=int(r['win']);g['first_boss_wins']+=int(bool(r.get('stage2')))
        results[policy]={'checkpoint_sha256':sha(checkpoint),'version':blob['version'],
                         'seconds':time.time()-started,'by_snapshot_source':dict(by)}
        print(policy,json.dumps(results[policy],ensure_ascii=False),flush=True)
        del net,blob
        torch.cuda.empty_cache()
    write_json(out/'summary.json',{'scope':'fixed player states and paired reseeds; same mode-as-run policy inputs',
        'not_full_run_win_rate':True,'snapshot_count':len(items)//3,'repeats_per_snapshot':3,'results':results})


if __name__=='__main__':
    main()
