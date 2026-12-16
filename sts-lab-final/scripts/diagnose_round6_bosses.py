"""Matched R5 policy comparison on development-only native transplants.

96 states x 2 fresh reseeds x 2 policies = 384 diagnostic games.
No resource intervention, search, optimizer update or training-state export.
"""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import copy
import gzip
import hashlib
import json
import os
import sys
import threading
import time

from lab import ROOT, RUNTIME, require_engine, engine_dll, write_json
from long_run import read, sha, paired_outcomes
from three_gpu import ensure_idle

OUT=ROOT/'artifacts/round6-diagnosis/matched-bosses'
FOLDERS={n:ROOT/f'artifacts/eval-a10-round5-{n}-final' for n in ('continue','chain_curriculum')}


def bosses(row):return [c for c in row['combats'] if c['act']==2 and c['room']=='Boss']


def tape(source,row):
    with gzip.open(FOLDERS[source]/'A10/replays'/f"v{row['version']}_{row['seed']}.jsonl.gz",'rt') as f:
        h=json.loads(next(f));frames=[json.loads(s) for s in f if s.strip()]
    assert h['seed']==row['seed'] and h['steps']==len(frames)
    return frames


def choose(rows,group,n,stage):
    groups=defaultdict(list)
    for r in rows:groups[group(r)].append(r)
    chosen=[]
    for key,items in sorted(groups.items()):
        bins=defaultdict(list)
        for r in items:
            b=bosses(r)[stage];band=min(3,int(4*b['hp']/max(1,b['max_hp'])))
            bins[band].append(r)
        for b in bins:bins[b].sort(key=lambda r:hashlib.sha256(r['seed'].encode()).hexdigest())
        selected=[]
        while len(selected)<n:
            before=len(selected)
            for b in sorted(bins):
                if bins[b] and len(selected)<n:selected.append(bins[b].pop(0))
            assert len(selected)>before,('Insufficient states',key)
        chosen.extend(selected)
    return chosen


def prepare():
    import numpy as np
    from sts2env import Sts2Env
    from sts2env.protocol import parse
    from sts2rl.replay import describe
    OUT.mkdir(parents=True,exist_ok=False)
    chains=[];seconds=[];source_files={}
    for source,folder in FOLDERS.items():
        files=sorted(folder.glob('runs_s*.jsonl'))
        source_files.update({str(f.relative_to(ROOT)):sha(f) for f in files})
        rows=[json.loads(s) for f in files for s in f.read_text().splitlines() if s.strip()]
        xs=choose([r for r in rows if r.get('boss3')],lambda r:(r['boss3']['encounter'],r['boss3']['next_encounter']),4,0)
        assert len(xs)==24
        for r in xs:
            b=r['boss3'];snap=json.loads(b['snap']);assert snap.get('rng') is None
            chains.append({'source':source,'source_seed':r['seed'],'original_entry':bosses(r)[0],
                'spec':{'character':'IRONCLAD','ascension':10,'act':2,'room':'Boss','encounter':b['encounter'],
                        'next_encounter':b['next_encounter'],'player_snapshot':b['snap']}})
        xs=choose([r for r in rows if len(bosses(r))==2],lambda r:bosses(r)[1]['encounter'],8,1)
        assert len(xs)==24
        def reconstruct(r):
            frames=tape(source,r);bs=bosses(r)
            idx=next(i for i,f in enumerate(frames) if f['g'][1]==bs[1]['floor'] and f['g'][8])
            boundary=idx-1;assert not frames[boundary]['g'][8]
            req={'op':'reset','mode':'run','character':'IRONCLAD','ascension':10,'seed':r['seed'],
                 'obs_format':29,'loop_cut':True,'stall_turns':20,'snapshots':True,'route_summary':True,
                 'future_content':True,'replay':[f['a'] for f in frames[:boundary]]}
            with (OUT/f'reconstruct-{source}-{r["seed"]}.log').open('w') as log,Sts2Env(log=log) as env:
                env._proc.send(req);o=parse(env._proc.recv())
                d=describe(o,frames[boundary]['a'],np.zeros(o.num_actions))
                assert d['g']==frames[boundary]['g'] and d['c']==frames[boundary]['c']
                snap=env.player()['snapshot'];assert json.loads(snap).get('rng') is None
                entered=env.step(frames[boundary]['a'])
                d=describe(entered,frames[idx]['a'],np.zeros(entered.num_actions))
                assert d['g']==frames[idx]['g'] and d['c']==frames[idx]['c'] and int(entered.hp)==bs[1]['hp']
            return {'source':source,'source_seed':r['seed'],'original_entry':bs[1],
                    'boundary_reproduced':True,'entry_reproduced':True,'replay_prefix_steps':boundary,
                    'spec':{'character':'IRONCLAD','ascension':10,'act':2,'room':'Boss','second':True,
                            'encounter':bs[1]['encounter'],'prev_encounter':bs[0]['encounter'],'player_snapshot':snap}}
        with ThreadPoolExecutor(max_workers=4) as pool:seconds.extend(pool.map(reconstruct,xs))
        print('prepared',source,flush=True)
    for cases in (chains,seconds):
        for i,c in enumerate(cases):c['id']=i
    write_json(OUT/'exam.json',{'created_at':time.time(),'engine_sha256':sha(engine_dll()),'source_files':source_files,
        'selection':'Per source and ordered encounter, round-robin HP quartiles, seed-hash order; never condition on wins',
        'scope':'Development diagnostic-only states, forbidden as training inputs','repeats':2,
        'chain_cases':chains,'second_cases':seconds})


def run():
    import torch
    from sts2rl.evaluator import play
    from sts2rl.model import ModelConfig,PolicyValueNet,load_state
    ensure_idle();torch.set_num_threads(2)
    exam=read(OUT/'exam.json');assert exam['engine_sha256']==sha(engine_dll())
    for path,h in exam['source_files'].items():assert sha(ROOT/path)==h
    target=OUT/'tests';target.mkdir(exist_ok=False)
    report={'state':'running','started_at':time.time(),'scope':'Matched reseeded diagnostics, NOT full-run victory rate',
            'exam_sha256':sha(OUT/'exam.json'),'engine_sha256':exam['engine_sha256'],'trials':{}}
    for policy,folder in FOLDERS.items():
        ckpt=folder/'checkpoint.pt';blob=torch.load(ckpt,map_location='cpu',weights_only=False)
        net=PolicyValueNet(ModelConfig(**blob['config']['model'])).eval().to('cuda:2');load_state(net,blob['state'])
        for kind in ('chain','second'):
            name=policy+'_'+kind;dest=target/name;dest.mkdir();items=[]
            for case in exam[kind+'_cases']:
                for repeat in range(2):
                    spec=copy.deepcopy(case['spec']);spec['seed']=f'STSLAB_R6_DIAG_{kind}_{case["id"]:04d}_{repeat}'
                    items.append({'tag':len(items),'spec':spec})
            iterator=iter(items)
            def next_task():
                item=next(iterator,None)
                return None if item is None else ({'mode':'combat',**item,'obs_format':29,'future_content':True,'loop_cut':True,'stall_turns':20},0,'exam')
            start=time.time()
            with (dest/'results.jsonl').open('w') as f:
                def record(r):f.write(json.dumps(r)+'\n');f.flush()
                results=play(net,'cuda:2',next_task,8,threading.Event(),None,{'exam':3000},
                    str(dest/'loops.txt'),blob['version'],policy={'mode_as':1},on_result=record,time_cap=180)
            assert len(results)==96 and {r['tag'] for r in results}==set(range(96))
            assert not any(r['stuck'] for r in results)
            report['trials'][name]={'runs':96,'wins':sum(r['win'] for r in results),
                'first_boss_wins':sum(bool(r.get('stage2')) for r in results) if kind=='chain' else None,
                'seconds':time.time()-start,'checkpoint_sha256':sha(ckpt),'policy_input_mode':1}
            write_json(OUT/'results.json',report);print(name,json.dumps(report['trials'][name]),flush=True)
        del net,blob;torch.cuda.empty_cache()
    report['paired']={}
    for kind in ('chain','second'):
        wins={}
        for policy in FOLDERS:
            rows=[json.loads(s) for s in (target/f'{policy}_{kind}'/'results.jsonl').read_text().splitlines()]
            wins[policy]={r['tag']:bool(r['win']) for r in rows}
        pair=paired_outcomes(wins['chain_curriculum'],wins['continue'])
        # Resample entire state clusters, keeping its two reseeds paired.
        import numpy as np
        delta=np.array([sum(int(wins['chain_curriculum'][2*i+j])-int(wins['continue'][2*i+j]) for j in range(2))/2 for i in range(48)])
        rng=np.random.default_rng(606);means=delta[rng.integers(0,48,size=(10000,48))].mean(axis=1)
        pair['state_cluster_bootstrap_difference_95']=[float(v) for v in np.quantile(means,[.025,.975])]
        pair['cluster_count']=48
        report['paired'][kind]=pair
    report.update(state='passed',ended_at=time.time(),limitations=[
        'Two reseeds per state are clustered; ordinary paired p-values are descriptive only.',
        'Transplants and mode_as=run do not reproduce every full-run context feature.',
        'Stratified development states are not a representative full-run evaluation population.',
        'No artificial HP/potion restoration; no training or search.'])
    write_json(OUT/'results.json',report)


def mode_probe():
    """Additional 192 games to isolate the candidate's mode embedding transfer."""
    import numpy as np
    import torch
    from sts2rl.evaluator import play
    from sts2rl.model import ModelConfig,PolicyValueNet,load_state
    ensure_idle();torch.set_num_threads(2)
    exam=read(OUT/'exam.json');prior=read(OUT/'results.json')
    assert prior['state']=='passed' and prior['exam_sha256']==sha(OUT/'exam.json')
    assert exam['engine_sha256']==sha(engine_dll())
    dest=OUT/'mode-probe';dest.mkdir(exist_ok=False)
    ckpt=FOLDERS['chain_curriculum']/'checkpoint.pt'
    assert sha(ckpt)==prior['trials']['chain_curriculum_chain']['checkpoint_sha256']
    blob=torch.load(ckpt,map_location='cpu',weights_only=False)
    net=PolicyValueNet(ModelConfig(**blob['config']['model'])).eval().to('cuda:2');load_state(net,blob['state'])
    report={'state':'running','scope':'Only policy mode input changed, same candidate/checkpoint/states/seeds; diagnostic-only',
            'checkpoint_sha256':sha(ckpt),'exam_sha256':sha(OUT/'exam.json'),'trials':{}}
    for kind in ('chain','second'):
        items=[]
        for case in exam[kind+'_cases']:
            for repeat in range(2):
                spec=copy.deepcopy(case['spec']);spec['seed']=f'STSLAB_R6_DIAG_{kind}_{case["id"]:04d}_{repeat}'
                items.append({'tag':len(items),'spec':spec})
        it=iter(items)
        def next_task():
            item=next(it,None)
            return None if item is None else ({'mode':'combat',**item,'obs_format':29,'future_content':True,'loop_cut':True,'stall_turns':20},0,'exam')
        start=time.time()
        with (dest/f'{kind}.jsonl').open('w') as f:
            def record(r):f.write(json.dumps(r)+'\n');f.flush()
            rows=play(net,'cuda:2',next_task,8,threading.Event(),None,{'exam':3000},str(dest/f'{kind}-loops.txt'),
                      blob['version'],policy={'mode_as':0},on_result=record,time_cap=180)
        assert len(rows)==96 and {r['tag'] for r in rows}==set(range(96)) and not any(r['stuck'] for r in rows)
        other=[json.loads(s) for s in (OUT/f'tests/chain_curriculum_{kind}/results.jsonl').read_text().splitlines()]
        a={r['tag']:bool(r['win']) for r in rows};b={r['tag']:bool(r['win']) for r in other}
        pair=paired_outcomes(a,b)
        delta=np.array([sum(int(a[2*i+j])-int(b[2*i+j]) for j in range(2))/2 for i in range(48)])
        rng=np.random.default_rng(606);means=delta[rng.integers(0,48,size=(10000,48))].mean(axis=1)
        pair['state_cluster_bootstrap_difference_95']=[float(v) for v in np.quantile(means,[.025,.975])]
        report['trials'][kind]={'runs':96,'combat_mode_wins':sum(a.values()),'run_mode_wins':sum(b.values()),
            'first_boss_wins':sum(bool(r.get('stage2')) for r in rows) if kind=='chain' else None,
            'seconds':time.time()-start,'paired':pair}
        write_json(dest/'audit.json',report);print('mode_probe',kind,json.dumps(report['trials'][kind]),flush=True)
    report.update(state='passed',limitations=['A mode embedding effect on transplants does not establish full-run gain.',
        'Two reseeds are clustered within each state; report state-level uncertainty.',
        'Not authorization to switch full-run policy mode or force actions in gameplay.'])
    write_json(dest/'audit.json',report)


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('command',choices=['prepare','run','mode-probe']);args=p.parse_args()
    settings=read(ROOT/'artifacts/local-runtime.json');require_engine(settings)
    os.environ['STSLAB_DOTNET']=settings['dotnet'];os.environ['STS2_GAME_DIR']=settings['game_dir']
    sys.path.insert(0,str(RUNTIME/'python'))
    {'prepare':prepare,'run':run,'mode-probe':mode_probe}[args.command]()
