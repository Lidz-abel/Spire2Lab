"""Bounded three-arm A10 experiment, with independent wins as the primary metric.

One learner/actor pair shares each CUDA device. This is process parallelism, not
agent delegation. Existing baselines and upstream code remain untouched.
"""
import concurrent.futures
import hashlib
import json
import math
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import time

from lab import ROOT, write_json

ROUND = 'a10-round1'
OUT = ROOT/'artifacts'/ROUND
BASE = ROOT/'artifacts/eval-start-final/checkpoint.pt'
BASE_STEPS = 1049186
ADDED_STEPS = 64 * 32768
VALID_PREFIX = 'STSLAB_R1_VALID_'
CONFIRM_PREFIX = 'STSLAB_R1_CONFIRM_'


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def rows(path):
    if not path.exists(): return []
    data = path.read_bytes().splitlines(keepends=True)
    return [json.loads(s) for s in data if s.endswith(b'\n')]


def prepare():
    if OUT.exists(): raise RuntimeError('Round already exists; inspect its live process/status instead of relaunching')
    assert sha(BASE) == 'a5d14dd8de33328b0b78848ff0d0f125519f6b2c20d8b91edc7f2745a819d311'
    base = json.loads((ROOT/'runs/ironclad-start/config.json').read_text())
    assert base['seed'] == 0 and base['character'] == 'IRONCLAD'
    boss = dict(boss_fraction=.45, boss_act_probs=[.65,.30,.05],
                act1_fraction=.10, act2_fraction=.20, act3_fraction=.05,
                mix_fraction=.20, act2_elite_share=.25)
    construction = dict(boss, run_fraction=.625, macro_pi_coef=2.0,
        ent_coef_macro=.08,
        explore_probs={'card_reward':.12,'rest':.15,'shop':.08},
        explore_temper={**base['explore_temper'],
            'card_reward':[1.5,.1],'rest':[1.5,.1],'shop':[1.5,.1]})
    specs = [('control',{}),('boss',boss),('build',construction)]
    targets = [(name, ROOT/'runs'/f'{ROUND}-{name}') for name,_ in specs]
    if any(p.exists() for _,p in targets): raise RuntimeError('Branch directory exists; refuse to overwrite')
    OUT.mkdir(parents=True)
    arms=[]
    for device,(name,overrides) in enumerate(specs):
        run=ROOT/'runs'/f'{ROUND}-{name}'
        run.mkdir(parents=True)
        shutil.copyfile(BASE,run/'latest.pt')
        assert sha(run/'latest.pt')==sha(BASE)
        write_json(run/'status.json',{'version':32,'total_steps':BASE_STEPS})
        write_json(run/'launch-config.json',base)
        cfg={**base,**overrides,'run_dir':str(run),'actors':2,'envs_per_actor':16,
             'learner_device':f'cuda:{device}','actor_device':f'cuda:{device}',
             'seed':101,'total_steps':BASE_STEPS+ADDED_STEPS,'save_every':8}
        assert abs(sum(cfg[k] for k in ['boss_fraction','act1_fraction','act2_fraction','act3_fraction','mix_fraction'])-1)<1e-9
        assert cfg['explore_offpolicy'] and cfg['train_bonus_hp']==0
        config=ROOT/'configs/experiments'/f'{ROUND}-{name}.json'
        write_json(config,cfg)
        provenance={'parent_checkpoint':str(BASE),'parent_sha256':sha(BASE),
                    'parent_version':32,'parent_steps':BASE_STEPS,'training_seed':101,
                    'treatment_overrides':overrides,'optimizer':'inherited unchanged from v32',
                    'common_resource_change':'2 actors x16 envs; learner and actors share the arm GPU'}
        write_json(run/'branch-provenance.json',provenance)
        arms.append({'name':name,'run':str(run),'config':str(config),'device':f'cuda:{device}',
                     'treatment_overrides':overrides,'state':'prepared'})
    plan={'round':ROUND,'status':'prepared','parent_sha256':sha(BASE),'base_steps':BASE_STEPS,
          'added_steps_per_arm':ADDED_STEPS,'target_cumulative_steps':BASE_STEPS+ADDED_STEPS,
          'primary_metric':'A10 whole-run wins on identical independent seeds',
          'secondary_metrics':'act passage, conditional boss success, mean floor; diagnostic only',
          'validation':{'runs_per_arm':128,'seed_prefix':VALID_PREFIX},
          'confirmation':{'trigger':'any validation wins > 0','runs_per_arm':256,'seed_prefix':CONFIRM_PREFIX},
          'selection_rule':'No wins means no win-rate leader. Positive point estimates are candidates, not proof of superiority. No automatic replacement of baseline.',
          'attribution':'Package-level comparison, single training seed; no per-parameter causal claims.',
          'arms':arms,'created_at':time.time()}
    write_json(OUT/'plan.json',plan)
    return plan


def execute(args, log_path):
    with log_path.open('w') as log:
        process=subprocess.Popen(args,cwd=ROOT,stdout=log,stderr=subprocess.STDOUT)
        return process


def evaluation(arm, phase, n, prefix):
    run=Path(arm['run']); folder=ROOT/'artifacts'/f"eval-{ROUND}-{arm['name']}-{phase}"
    args=[sys.executable,str(ROOT/'scripts/lab.py'),'eval','--ckpt',str(run/'latest.pt'),
          '--out',str(folder),'--runs',str(n),'--seed-prefix',prefix,'--device',arm['device'],'--envs','8']
    process=execute(args,OUT/f"{arm['name']}-{phase}.console.log")
    code=process.wait()
    if code: raise RuntimeError(f'{phase} failed: return code {code}')
    manifest=json.loads((folder/'eval-manifest.json').read_text())
    data=[r for f in folder.glob('runs_s*.jsonl') for r in rows(f)]
    assert manifest['state']=='completed' and manifest['checkpoint_sha256']==sha(run/'latest.pt')
    assert len(data)==len({r['seed'] for r in data})==n
    assert all(r['asc']==10 and r['character']=='IRONCLAD' and r['seed'].startswith(prefix) for r in data)
    if any(r['stuck'] for r in data): raise RuntimeError('Evaluation contains stuck episodes; investigate before comparing wins')
    wins=sum(r['win'] for r in data);p=wins/n;z=1.96
    mid=(p+z*z/(2*n))/(1+z*z/n);half=z*math.sqrt(p*(1-p)/n+z*z/(4*n*n))/(1+z*z/n)
    bosses={}
    for r in data:
        for i,c in enumerate(r['combats']):
            if c['room']!='Boss':continue
            b=bosses.setdefault(f"act{c['act']+1}:{c['encounter']}",[0,0])
            lost=i==len(r['combats'])-1 and c['floor']==r['floor'] and not r['win']
            b[0]+=int(not lost);b[1]+=1
    result={'runs':n,'wins':wins,'win_rate':p,'wilson_95':[mid-half,mid+half],
            'mean_floor':statistics.mean(r['floor'] for r in data),
            'reach_act2':sum(r['act']>=1 or r['win'] for r in data),
            'reach_act3':sum(r['act']>=2 or r['win'] for r in data),
            'boss_wins_encounters':bosses,'version':data[0]['version'],
            'directory':str(folder),'checkpoint_sha256':manifest['checkpoint_sha256']}
    write_json(folder/'summary.json',result)
    return result


def train_arm(arm):
    state={**arm,'state':'starting','started_at':time.time()}
    path=OUT/f"{arm['name']}.json"
    write_json(path,state)
    try:
        args=[sys.executable,str(ROOT/'scripts/lab.py'),'train','--config',arm['config'],
              '--run-dir',arm['run'],'--resume','--note',f"自主实验第一轮/{arm['name']}：同v32优化器；A10胜率优先；成组策略对照"]
        process=execute(args,OUT/f"{arm['name']}-train.console.log")
        state.update(state='training',launcher_pid=process.pid)
        write_json(path,state)
        while process.poll() is None:
            current=rows(Path(arm['run'])/'log.jsonl')
            if current:
                last=current[-1]
                state['progress']={k:last[k] for k in ['version','total_steps','sps','nan_skipped','stuck','run_win_rate','run_floor_mean']}
                state['observed_at']=time.time();write_json(path,state)
            time.sleep(5)
        if process.returncode:raise RuntimeError(f'train exited {process.returncode}')
        data=rows(Path(arm['run'])/'log.jsonl')
        assert data and data[0]['version']==33 and data[-1]['total_steps']>=BASE_STEPS+ADDED_STEPS
        if sum(r['nan_skipped'] for r in data): raise RuntimeError('Nonfinite gradient skips; inspect before comparing')
        state.update(state='validating',training_ended_at=time.time(),
                     actual_steps=data[-1]['total_steps'],updates=len(data),
                     training_stuck=sum(r['stuck'] for r in data),
                     checkpoint_sha256=sha(Path(arm['run'])/'latest.pt'))
        write_json(path,state)
        state['validation']=evaluation(arm,'validation',128,VALID_PREFIX)
        state.update(state='validated',ended_at=time.time())
    except Exception as exc:
        state.update(state='failed',error=str(exc),ended_at=time.time())
    write_json(path,state)
    return state


def main():
    plan=prepare()
    status={**plan,'status':'running','started_at':time.time()}
    write_json(OUT/'status.json',status)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futures=[pool.submit(train_arm,arm) for arm in plan['arms']]
        results=[f.result() for f in futures]
    status['arms']=results
    if any(r['state']=='failed' for r in results):
        status.update(status='failed',ended_at=time.time())
        write_json(OUT/'status.json',status)
        raise SystemExit(2)
    if any(r['validation']['wins'] for r in results):
        status['status']='confirming';write_json(OUT/'status.json',status)
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            jobs={pool.submit(evaluation,arm,'confirmation',256,CONFIRM_PREFIX):arm for arm in results}
            for job,arm in jobs.items():
                try:arm['confirmation']=job.result()
                except Exception as exc:arm['confirmation_error']=str(exc)
        status['conclusion']='Inspect independent confirmation; win-rate point differences alone do not prove superiority.'
    else:
        status['conclusion']='All arms have zero validation wins. No win-rate leader; diagnostic progress is not a victory-rate improvement.'
    status.update(status='completed' if not any('confirmation_error' in r for r in results) else 'confirmation_failed',ended_at=time.time())
    write_json(OUT/'status.json',status)
    print(json.dumps(status,ensure_ascii=False,indent=2),flush=True)


if __name__=='__main__':main()
