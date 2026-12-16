"""Matched-RNG, one-turn defense checks on flagged development replay states.

No heuristic is deployed. Findings concern selected local decisions, not a
full-run policy improvement. Clone restoration retains the original RNG.
"""
import json
import os
from pathlib import Path
import sys
import time

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from lab import RUNTIME,require_engine,write_json,engine_dll
from long_run import read,sha
from diagnose_round4_bosses import FOLDERS,OUT,replay


def main():
    settings=read(ROOT/'artifacts/local-runtime.json');require_engine(settings)
    os.environ['STSLAB_DOTNET']=settings['dotnet'];os.environ['STS2_GAME_DIR']=settings['game_dir']
    sys.path.insert(0,str(RUNTIME/'python'))
    import numpy as np
    from sts2env.env import Sts2Env
    from sts2env.protocol import parse
    from sts2rl.replay import describe
    dest=OUT/'defense-probe';dest.mkdir(exist_ok=False)
    examples=read(OUT/'observational.json')['sources']['lower_noise']['examples']
    rows={r['seed']:r for f in FOLDERS['lower_noise'].glob('runs_s*.jsonl') for r in [json.loads(s) for s in f.read_text().splitlines()]}
    vocab=(RUNTIME/'engine/catalog/vocab.txt').read_text().splitlines()
    report={'engine_sha256':sha(engine_dll()),'started_at':time.time(),'cases':[],
            'scope':'Selected defensive-action flags; identical restored native state/RNG; one-turn outcome only'}
    def frame(o,action=0):
        if o.done:return {'done':True,'win':bool(o.victory),'stuck':bool(o.stuck),'hp':int(o.hp)}
        d=describe(o,action,np.zeros(o.num_actions))
        return {'done':False,'hp':int(o.hp),'turn':d['g'][7],'block':d.get('pl',{}).get('b'),
                'decision':int(o.decision),'predicted_loss':d.get('pl',{}).get('et',[0,0])[1]}
    for label,items in examples.items():
        for example in items:
            row=rows[example['seed']];fs=replay('lower_noise',row)
            index=next(i for i,f in enumerate(fs) if f['g'][1]==example['floor'] and f['g'][7]==example['turn']
                       and f['g'][2]==example['hp'] and f['g'][5]==example['energy'] and f['c'][f['a']][0]==1)
            expected=fs[index];legal={c[1][1] for c in expected['c'] if c[0]==2 and c[1]}
            blocks=sorted([h for h in expected['hand'] if h[0] in legal and h[3] and h[5]>0],key=lambda h:-h[5])
            best=blocks[0];action=next(i for i,c in enumerate(expected['c']) if c[0]==2 and c[1] and c[1][1]==best[0])
            req={'op':'reset','mode':'run','character':'IRONCLAD','ascension':10,'seed':row['seed'],
                 'obs_format':29,'loop_cut':True,'stall_turns':20,'snapshots':True,'route_summary':True,
                 'replay':[f['a'] for f in fs[:index]]}
            case={'source_seed':row['seed'],'step':index,'stage':label,'original':example,
                  'alternative_card':vocab[best[0]],'alternative_action':action}
            with (dest/f'{row["seed"]}-{index}.log').open('w') as log,Sts2Env(log=log) as env:
                env._proc.send(req);root=parse(env._proc.recv())
                actual=describe(root,expected['a'],np.zeros(root.num_actions))
                assert actual['g']==expected['g'] and actual['c']==expected['c']
                env.snapshot(0)
                original=env.step(expected['a']);case['original_next']=frame(original)
                restored=env.restore(0)
                assert describe(restored,expected['a'],np.zeros(restored.num_actions))['g']==expected['g']
                alternative=env.step(action);case['after_card']=frame(alternative)
                if not alternative.done:
                    end=[i for i,c in enumerate(alternative.cand_ints) if int(c[0])==1]
                    if end:alternative=env.step(end[0]);case['alternative_next']=frame(alternative)
                    else:case['not_comparable']='Nested decision after defense; no arbitrary default chosen'
                else:case['alternative_next']=frame(alternative)
                # Replaying the original branch must produce the same next observation.
                env.restore(0);repeat=env.step(expected['a'])
                assert frame(repeat)==case['original_next']
                case['original_repeat_matches']=True
            a=case.get('alternative_next');b=case['original_next']
            if a and not a['done'] and not b['done'] and a['turn']==b['turn'] and a['turn']>example['turn']:
                case['comparable_next_turn']=True;case['hp_saved']=a['hp']-b['hp']
            else:case['comparable_next_turn']=False
            report['cases'].append(case);write_json(dest/'results.json',report)
            print(json.dumps(case),flush=True)
    report['audit']='passed';report['completed_at']=time.time()
    report['limitations']=['Cases selected because they looked suspicious; not a representative policy benchmark.',
        'One extra defensive action followed by end turn, not complete action search.',
        'Immediate HP savings do not prove increased eventual victory or justify a universal defense rule.']
    write_json(dest/'results.json',report)


if __name__=='__main__':main()
