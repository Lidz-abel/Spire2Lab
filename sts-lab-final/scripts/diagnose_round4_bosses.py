"""Frozen development-state diagnosis; never trains or changes runtime sources.

describe: analyze logged encounters, replay decisions and curriculum sampling.
prepare: reconstruct selected pre-second-Boss states from original action tapes.
run: paired policy/mode and HP/potion sensitivity tests on reseeded transplants.
All sampled evaluation states are diagnostic-only and must not enter training.
"""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import copy
import gzip
import hashlib
import json
import os
from pathlib import Path
import statistics
import sys
import threading
import time

from lab import ROOT, RUNTIME, require_engine, engine_dll, write_json
from long_run import sha, read, paired_outcomes
from analyze_round2 import load_runs

OUT=ROOT/'artifacts/a10-round4/boss-diagnosis'
FOLDERS={n:ROOT/f'artifacts/eval-a10-round4-{n}-confirmation' for n in ['parent','lower_noise']}


def boss_fights(row):
    return [c for c in row['combats'] if c['act']==2 and c['room']=='Boss']


def replay(source,row):
    path=FOLDERS[source]/'A10/replays'/f"v{row['version']}_{row['seed']}.jsonl.gz"
    with gzip.open(path,'rt') as f:
        header=json.loads(next(f));frames=[json.loads(s) for s in f if s.strip()]
    assert len(frames)==header['steps'] and header['seed']==row['seed']
    assert header['version']==row['version'] and header['win']==row['win']
    return frames


def mean(xs):
    return statistics.mean(xs) if xs else None


def describe():
    report={'scope':'Frozen development confirmation replays; observational flags are not optimality proofs',
            'engine_sha256':sha(engine_dll()),'sources':{},'curriculum':{}}
    vocab=(RUNTIME/'engine/catalog/vocab.txt').read_text().splitlines()
    for source,folder in FOLDERS.items():
        rows=load_runs(folder);pairs=defaultdict(list);second=[];flags=Counter();examples=defaultdict(list)
        first_survivors=[];stage_stats=defaultdict(Counter);decks=[]
        for row in rows:
            bosses=boss_fights(row)
            if not bosses:continue
            frames=replay(source,row);b=row['boss3']
            pairs[(b['encounter'].removeprefix('ENCOUNTER.'),b['next_encounter'].removeprefix('ENCOUNTER.'))].append(row)
            snap=json.loads(b['snap']);decks.append({'cards':len(snap['deck']),
                'basics':sum(c['id'] in ['CARD.STRIKE_IRONCLAD','CARD.DEFEND_IRONCLAD'] for c in snap['deck'])})
            if len(bosses)==2:
                a,z=bosses;second.append({**z,'seed':row['seed'],'win':bool(row['win']),
                    'hp_fraction':z['hp']/z['max_hp'],'first_hp_fraction':a['hp']/a['max_hp'],
                    'first_potions':a['potions'],'first_encounter':a['encounter']})
                first_survivors.append((a['hp']/a['max_hp'],z['hp']/z['max_hp'],a['potions'],z['potions']))
            for idx,boss in enumerate(bosses,1):
                fs=[f for f in frames if f['g'][1]==boss['floor'] and f['g'][8]]
                totals=stage_stats[str(idx)];totals['encounters']+=1
                totals['max_turn_sum']+=max((f['g'][7] for f in fs),default=0)
                for f in fs:
                    chosen=f['c'][f['a']]
                    if chosen[0]==3:
                        totals['potion_use_actions']+=1
                        totals[f'potion_use_turn_{f["g"][7]}']+=1
                    if chosen[0]!=1:continue
                    totals['end_turns']+=1
                    legal=[c for c in f['c'] if c[0]==2]
                    if legal and f['g'][5]>0:
                        totals['end_turn_with_energy_and_legal_card']+=1
                    if f.get('pl',{}).get('et',[0,0])[1]>0:
                        ids={c[1][1] for c in legal if c[1]}
                        block=[h for h in f.get('hand',[]) if h[0] in ids and h[3] and h[5]>0]
                        if block:
                            totals['end_turn_with_legal_block_and_predicted_loss']+=1
                            if len(examples[f'block_stage{idx}'])<4:
                                examples[f'block_stage{idx}'].append({'seed':row['seed'],'floor':boss['floor'],
                                    'turn':f['g'][7],'hp':f['g'][2],'energy':f['g'][5],
                                    'predicted_loss':f['pl']['et'][1],
                                    'legal_block_cards':[[vocab[h[0]],h[5]] for h in block]})
                lost=(idx==len(bosses) and not row['win'])
                if lost and fs:
                    last=fs[-1];totals['losses']+=1
                    if last['pot'] and last['c'][last['a']][0]!=3:
                        totals['loss_with_potions_before_last_action']+=1
            for f in frames:
                c=f['c'][f['a']];key=vocab[c[1][1]] if c[1] else None
                if f['d']==7 and key=='REST:SMITH':flags['smith']+=1
                if f['d']==7 and key=='REST:HEAL':
                    flags['heal']+=1
                    if f['g'][2]/max(1,f['g'][3])>=.8 and any(c[1] and vocab[c[1][1]]=='REST:SMITH' for c in f['c']):
                        flags['heal_at_80pct_with_smith']+=1
        hp_bins={}
        for label,lo,hi in [('0-25%',0,.25),('25-50%',.25,.5),('50-75%',.5,.75),('75-100%',.75,1.01)]:
            items=[x for x in second if lo<=x['hp_fraction']<hi]
            hp_bins[label]={'n':len(items),'wins':sum(x['win'] for x in items)}
        pair_stats={f'{a} -> {b}':{'n':len(rs),'first_wins':sum(len(boss_fights(r))==2 for r in rs),
                    'chain_wins':sum(r['win'] for r in rs)} for (a,b),rs in sorted(pairs.items())}
        report['sources'][source]={'full_runs':len(rows),'first_boss_entries':sum(len(rs) for rs in pairs.values()),
            'pair_stats':pair_stats,'second_entries':len(second),'second_hp_bins':hp_bins,
            'second_no_potions':sum(x['potions']==0 for x in second),
            'matched_first_survivors':{'n':len(first_survivors),
                'mean_first_hp_fraction':mean([x[0] for x in first_survivors]),
                'mean_second_hp_fraction':mean([x[1] for x in first_survivors]),
                'mean_first_potions':mean([x[2] for x in first_survivors]),
                'mean_second_potions':mean([x[3] for x in first_survivors])},
            'boss_decision_flags':dict(stage_stats),'macro_flags_among_boss_reachers':dict(flags),
            'mean_deck_at_first':mean([x['cards'] for x in decks]),'mean_basics_at_first':mean([x['basics'] for x in decks]),
            'examples':dict(examples),'second_cases':second}
        print('described',source,report['sources'][source]['first_boss_entries'],flush=True)
    for arm in ['continue','lower_noise']:
        run=ROOT/f'runs/a10-round4-{arm}';logs=[json.loads(s) for s in (run/'log.jsonl').read_text().splitlines()]
        pq=[json.loads(s) for s in (run/'boss_pq.jsonl').read_text().splitlines()]
        ordered=sorted(pq,key=lambda x:x['v']);bins=[]
        for i in range(5):
            xs=ordered[len(ordered)*i//5:len(ordered)*(i+1)//5]
            bins.append({'n':len(xs),'wins':sum(x['win'] for x in xs),'v_min':xs[0]['v'],'v_max':xs[-1]['v']})
        total=sum(v[2] for r in logs for v in r['cur'].values());chain=[r['cur'].get('boss3_chain',[0]*5) for r in logs]
        report['curriculum'][arm]={'chain_episodes':sum(v[0] for v in chain),'chain_wins':sum(v[3] for v in chain),
            'chain_fresh_fraction':sum(v[2] for v in chain)/total,'pq_rows':len(pq),'pq_value_quintiles':bins,
            'snapshot_identity_recorded':False,'snapshot_pool_restored':False}
    report['configured_chain_fraction_of_practice_resets_when_pools_available']=.3*.4*(1-.3)*(1-.3)
    write_json(OUT/'observational.json',report)


def stratified(rows,key,count):
    groups=defaultdict(list)
    for r in rows:groups[key(r)].append(r)
    result=[]
    for k,rs in sorted(groups.items()):
        # Selection fixed by seed hash, without using win/loss or policy score.
        result.extend(sorted(rs,key=lambda r:hashlib.sha256(r['seed'].encode()).hexdigest())[:count])
    return result


def prepare():
    from sts2env.env import Sts2Env
    from sts2env.protocol import parse
    from sts2rl.replay import describe as frame_description
    import numpy as np
    target=OUT/'exam.json'
    if target.exists():raise ValueError('Exam exists; do not overwrite')
    chains=[]
    for source,folder in FOLDERS.items():
        rows=load_runs(folder)
        selected=stratified([r for r in rows if r.get('boss3')],lambda r:(r['boss3']['encounter'],r['boss3']['next_encounter']),2)
        for r in selected:
            b=r['boss3'];assert json.loads(b['snap']).get('rng') is None
            chains.append({'id':len(chains),'source':source,'source_seed':r['seed'],
                'spec':{'character':'IRONCLAD','ascension':10,'act':2,'room':'Boss',
                        'encounter':b['encounter'],'next_encounter':b['next_encounter'],'player_snapshot':b['snap']}})
    rows=load_runs(FOLDERS['lower_noise'])
    selected=stratified([r for r in rows if len(boss_fights(r))==2],lambda r:boss_fights(r)[1]['encounter'],12)
    def reconstruct(r):
        frames=replay('lower_noise',r);bs=boss_fights(r)
        index=next(i for i,f in enumerate(frames) if f['g'][1]==bs[1]['floor'] and f['g'][8])
        boundary=index-1
        assert not frames[boundary]['g'][8]
        req={'op':'reset','mode':'run','character':'IRONCLAD','ascension':10,'seed':r['seed'],
             'obs_format':29,'loop_cut':True,'stall_turns':20,'snapshots':True,'route_summary':True,
             'replay':[f['a'] for f in frames[:boundary]]}
        with (OUT/f'reconstruct-{r["seed"]}.log').open('w') as log,Sts2Env(log=log) as env:
            env._proc.send(req);o=parse(env._proc.recv())
            actual=frame_description(o,frames[boundary]['a'],np.zeros(o.num_actions))
            assert actual['g']==frames[boundary]['g'] and actual['c']==frames[boundary]['c'],r['seed']
            snap=env.player()['snapshot'];player=json.loads(snap)
            assert player.get('rng') is None
            entered=env.step(frames[boundary]['a'])
            actual=frame_description(entered,frames[index]['a'],np.zeros(entered.num_actions))
            assert actual['g']==frames[index]['g'] and actual['c']==frames[index]['c'],r['seed']
            assert int(entered.hp)==bs[1]['hp']
        return {'source':'lower_noise','source_seed':r['seed'],'replay_prefix_steps':boundary,
                'boundary_reproduced':True,'entry_reproduced':True,'original_entry':bs[1],
                'original_first_potions':json.loads(r['boss3']['snap']).get('potions',[]),
                'spec':{'character':'IRONCLAD','ascension':10,'act':2,'room':'Boss',
                        'encounter':bs[1]['encounter'],'prev_encounter':bs[0]['encounter'],
                        'player_snapshot':snap}}
    with ThreadPoolExecutor(max_workers=4) as pool:
        seconds=list(pool.map(reconstruct,selected))
    for i,item in enumerate(seconds):item['id']=i
    write_json(target,{'created_at':time.time(),'engine_sha256':sha(engine_dll()),
        'scope':'Development diagnostics only; never import these snapshots into training',
        'selection':'Seed-hash selection within encounter strata, not conditioned on wins; second states require first-Boss survival',
        'repeats':2,'chain_cases':chains,'second_cases':seconds})
    print(json.dumps({'chain_cases':len(chains),'second_cases':len(seconds),'reconstruction':'passed'}),flush=True)


def run():
    import torch
    from sts2rl.actor import MODE_COMBAT,MODE_RUN
    from sts2rl.evaluator import play
    from sts2rl.model import ModelConfig,PolicyValueNet,load_state
    torch.set_num_threads(2)
    exam=read(OUT/'exam.json');assert exam['engine_sha256']==sha(engine_dll())
    target=OUT/'tests';target.mkdir(exist_ok=False)
    trials=[('chain_parent','parent','chain','original',MODE_RUN),
            ('chain_candidate','lower_noise','chain','original',MODE_RUN),
            ('chain_candidate_combat_mode','lower_noise','chain','original',MODE_COMBAT),
            ('second_parent','parent','second','original',MODE_RUN),
            ('second_candidate','lower_noise','second','original',MODE_RUN),
            ('second_candidate_full_hp','lower_noise','second','full_hp',MODE_RUN),
            ('second_candidate_restore_pots','lower_noise','second','restore_pots',MODE_RUN),
            ('second_candidate_both','lower_noise','second','both',MODE_RUN),
            ('second_candidate_combat_mode','lower_noise','second','original',MODE_COMBAT)]
    report={'scope':'Paired reseeded combat transplants, NOT full-run A10 evaluation or a training intervention',
            'engine_sha256':exam['engine_sha256'],'exam_sha256':sha(OUT/'exam.json'),'trials':{}}
    for name,policy,kind,variant,mode in trials:
        checkpoint=FOLDERS[policy]/'checkpoint.pt';blob=torch.load(checkpoint,map_location='cpu',weights_only=False)
        net=PolicyValueNet(ModelConfig(**blob['config']['model'])).eval().to('cuda:2');load_state(net,blob['state'])
        items=[]
        for case in exam[kind+'_cases']:
            for repeat in range(exam['repeats']):
                spec=copy.deepcopy(case['spec']);snap=json.loads(spec['player_snapshot']);original=copy.deepcopy(snap)
                if variant in ['full_hp','both']:snap['current_hp']=snap['max_hp']
                if variant in ['restore_pots','both']:snap['potions']=case['original_first_potions']
                allowed={'current_hp'} if variant=='full_hp' else {'potions'} if variant=='restore_pots' else {'current_hp','potions'} if variant=='both' else set()
                assert {k for k in snap if snap[k]!=original.get(k)}<=allowed
                spec['player_snapshot']=json.dumps(snap);spec['seed']=f'R4_DIAG_{kind}_{case["id"]:04d}_{repeat}'
                items.append({'tag':len(items),'spec':spec})
        iterator=iter(items)
        def next_task():
            item=next(iterator,None)
            if item is None:return None
            return {'mode':'combat',**item,'obs_format':29,'loop_cut':True,'stall_turns':20},MODE_COMBAT,'exam'
        dest=target/name;dest.mkdir();start=time.time()
        with (dest/'results.jsonl').open('w') as f:
            def record(r):f.write(json.dumps(r)+'\n');f.flush()
            results=play(net,'cuda:2',next_task,8,threading.Event(),None,{'exam':3000},
                str(dest/'loops.txt'),blob['version'],policy={'mode_as':mode},on_result=record,time_cap=180)
        assert len(results)==len(items) and {r['tag'] for r in results}==set(range(len(items)))
        assert not any(r['stuck'] for r in results)
        report['trials'][name]={'runs':len(results),'wins':sum(r['win'] for r in results),
            'first_boss_wins':sum(bool(r.get('stage2')) for r in results) if kind=='chain' else None,
            'seconds':time.time()-start,'checkpoint_sha256':sha(checkpoint),'policy_input_mode':mode,'variant':variant}
        write_json(OUT/'intervention-progress.json',report)
        print(name,json.dumps(report['trials'][name]),flush=True)
        del net,blob;torch.cuda.empty_cache()
    report['paired']={}
    for candidate,base in [('chain_candidate','chain_parent'),('chain_candidate_combat_mode','chain_candidate'),
        ('second_candidate','second_parent'),('second_candidate_full_hp','second_candidate'),
        ('second_candidate_restore_pots','second_candidate'),('second_candidate_both','second_candidate'),
        ('second_candidate_combat_mode','second_candidate')]:
        def wins(name):return {r['tag']:bool(r['win']) for r in [json.loads(s) for s in (target/name/'results.jsonl').read_text().splitlines()]}
        report['paired'][candidate+' vs '+base]=paired_outcomes(wins(candidate),wins(base))
    report['audit']='passed'
    report['limitations']=['Two reseeds per snapshot are clustered, not independent full runs; paired test values are descriptive.',
        'Diagnostic states originate from development evaluations, never training examples.',
        'HP/potion restoration is an artificial sensitivity test, not an achievable in-game action or approved training change.',
        'Mode changes test one input embedding; combat transplants differ in other context from whole runs.']
    write_json(OUT/'interventions.json',report)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('command',choices=['describe','prepare','run']);args=parser.parse_args()
    settings=read(ROOT/'artifacts/local-runtime.json');require_engine(settings)
    os.environ['STSLAB_DOTNET']=settings['dotnet'];os.environ['STS2_GAME_DIR']=settings['game_dir']
    sys.path.insert(0,str(RUNTIME/'python'));OUT.mkdir(exist_ok=True)
    {'describe':describe,'prepare':prepare,'run':run}[args.command]()
