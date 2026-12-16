"""Eight isolated resume updates per branch, with actual optimizer/resource audit."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from lab import ROOT, require_engine, write_json
from long_run import checkpoint_info, sha
from audit_curriculum import audit_run
from lab import RUNTIME


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audit-existing', action='store_true', help='Audit completed smoke runs without retraining')
    args = parser.parse_args()
    import torch
    torch.set_num_threads(4)
    settings = json.loads((ROOT/'artifacts/local-runtime.json').read_text())
    require_engine(settings)
    plan = json.loads((ROOT/'configs/ironclad-round5-plan.json').read_text())
    out = ROOT/'artifacts/a10-round5-preflight'
    if not args.audit_existing:
        out.mkdir(exist_ok=False)
    assert json.loads((ROOT/'artifacts/round5-instrumentation-check/audit.json').read_text())['state']=='passed'
    parent = Path(plan['arms'][0]['parent_checkpoint'])
    info = checkpoint_info(parent, verify=True)
    assert info['sha256'] == plan['arms'][0]['parent_sha256']
    state = {'state':'running', 'started_at':time.time(), 'pid':os.getpid(), 'arms':[],
             'source_hashes':{str(path.relative_to(ROOT)):sha(path) for path in [RUNTIME/'python/sts2rl'/f for f in ['actor.py','curriculum.py','train.py','curriculum_audit.py']]},
             'parent_sha256':info['sha256'], 'engine_sha256':plan['environment_sha256']}
    children=[]
    try:
        if args.audit_existing:
            previous=json.loads((out/'status.json').read_text())
            if not (out/'initial-status.json').exists():
                write_json(out/'initial-status.json',previous)
            assert previous['source_hashes']==state['source_hashes'], 'Runtime changed since smoke execution'
            state['started_at']=previous['started_at']
            state['audit_note']='Re-audited completed smoke checkpoints and closed compressed provenance archives; no additional training. Exact optimizer LRs checked from checkpoints.'
        for device,arm in enumerate(plan['arms']):
            run=ROOT/f'runs/a10-round5-smoke-{arm["name"]}'
            if args.audit_existing:
                config=out/f'{arm["name"]}.json'
                cfg=json.loads(config.read_text())
                session=json.loads((run/'monitor-session.json').read_text())
                assert session['state']=='completed' and session['returncode']==0
                children.append((None,run,cfg,arm['name']))
                state['arms'].append({'name':arm['name'],'run':str(run),'config':str(config),'returncode':0})
                continue
            run.mkdir(exist_ok=False)
            shutil.copy2(parent,run/'latest.pt')
            assert sha(run/'latest.pt')==info['sha256']
            cfg={**info['config'],**arm['overrides'],'run_dir':str(run),'seed':505,
                 'actors':2,'envs_per_actor':16,'actor_device':f'cuda:{device}',
                 'learner_device':f'cuda:{device}','save_every':1}
            cfg['total_steps']=info['total_steps']+8*cfg['batch_steps']
            config=out/f'{arm["name"]}.json';write_json(config,cfg)
            write_json(run/'launch-config.json',info['config'])
            write_json(run/'status.json',{'version':info['version'],'total_steps':info['total_steps']})
            log=(out/f'{arm["name"]}.log').open('w')
            process=subprocess.Popen([sys.executable,'scripts/lab.py','train','--config',str(config),
                '--run-dir',str(run),'--resume','--note','Round5 isolated eight-update resume/resource preflight'],
                cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,start_new_session=True,
                env={**os.environ,'STSLAB_CURRICULUM_AUDIT':'1','STSLAB_TRAIN_DEADLINE':str(time.time()+1500)})
            log.close();children.append((process,run,cfg,arm['name']))
            state['arms'].append({'name':arm['name'],'run':str(run),'pid':process.pid,'config':str(config)})
        write_json(out/'status.json',state)
        while any(p is not None and p.poll() is None for p,_,_,_ in children):
            state['observed_at']=time.time()
            for entry,(proc,run,_,_) in zip(state['arms'],children):
                entry['returncode']=proc.poll()
                path=run/'log.jsonl'
                if path.exists():
                    rows=[json.loads(s) for s in path.read_text().splitlines()]
                    if rows: entry['progress']={k:rows[-1].get(k) for k in ['version','total_steps','lr_now','muon_lr','sps','nan_skipped','stuck']}
            write_json(out/'status.json',state)
            if any(p.poll() not in (None,0) for p,_,_,_ in children):
                raise RuntimeError('Preflight child failed; inspect logs')
            time.sleep(5)
        old=torch.load(parent,map_location='cpu',weights_only=False)
        results=[]
        for proc,run,cfg,name in children:
            assert proc is None or proc.returncode==0
            rows=[json.loads(s) for s in (run/'log.jsonl').read_text().splitlines()]
            newinfo=checkpoint_info(run/'latest.pt',verify=True)
            new=torch.load(run/'latest.pt',map_location='cpu',weights_only=False)
            assert len(rows)==8 and newinfo['version']==info['version']+8
            assert newinfo['total_steps']>=cfg['total_steps']
            assert all(r['nan_skipped']==0 and r['stuck']==0 and r['stale_steps']==0 for r in rows)
            assert all(r['lr_now']==round(cfg['lr'],4) and r['muon_lr']==round(cfg['muon_lr'],4) for r in rows)
            assert all(abs(g['lr']-cfg['lr'])<1e-12 for g in new['opt']['param_groups'])
            assert abs(new['muon']['lr']-cfg['muon_lr'])<1e-12
            assert all(abs(g['lr']-cfg['fh_lr'])<1e-12 for g in new['fh_opt']['param_groups'])
            counters={}
            for opt in ['opt','fh_opt']:
                ds=[int(new[opt]['state'][k]['step'])-int(v['step']) for k,v in old[opt]['state'].items() if 'step' in v]
                assert min(ds)>=0 and max(ds)>0
                counters[opt]={'min_delta':min(ds),'max_delta':max(ds)}
            curriculum=audit_run(run,final=True)
            assert curriculum['accepted_steps']==newinfo['total_steps']-info['total_steps']
            write_json(out/f'{name}-curriculum.json',curriculum)
            changed=sum(not torch.equal(v,old['state'][k]) for k,v in new['state'].items())
            assert changed>100
            results.append({'name':name,'curriculum':curriculum,'updates':len(rows),'added_steps':newinfo['total_steps']-info['total_steps'],
                'effective_sps_excluding_first':(rows[-1]['total_steps']-rows[0]['total_steps'])/(rows[-1]['time']-rows[0]['time']),
                'batch_steps':cfg['batch_steps'],'actual_adam_lr':new['opt']['param_groups'][0]['lr'],
                'actual_muon_lr':new['muon']['lr'],'optimizer_counters':counters,'parameter_tensors_changed':changed,
                'max_policy_lag':max(r['lag'] for r in rows),'checkpoint':{k:v for k,v in newinfo.items() if k!='config'}})
        end=max(json.loads((run/'monitor-session.json').read_text())['ended_at'] for _,run,_,_ in children)
        samples=[json.loads(s) for s in (ROOT/'artifacts/monitor-resources.jsonl').read_text().splitlines()]
        samples=[s for s in samples if state['started_at']<=s['time']<=end]
        assert len(samples)>=5
        resources={'samples':len(samples),'scope':'whole machine, sampled every 10s; not instantaneous peaks',
                   'max_ram_used_gib':max(s['ram_used_gib'] for s in samples),
                   'max_cpu_util_percent':max(s['cpu_util'] for s in samples if s['cpu_util'] is not None),
                   'gpu_sampled_max_used_gib':{str(i):max(g['used_gib'] for s in samples for g in s['gpus'] if g['index']==i) for i in (1,2,3)}}
        assert all(sha(ROOT/p)==h for p,h in state['source_hashes'].items())
        for entry in state['arms']: entry['returncode']=0
        state.update(state='passed',ended_at=time.time(),results=results,resources=resources)
        write_json(out/'audit.json',state);write_json(out/'status.json',state)
        print(json.dumps(state,ensure_ascii=False,indent=2),flush=True)
    except BaseException as e:
        for proc,run,_,_ in children:
            if proc is not None and proc.poll() is None: (run/'STOP_REQUEST').write_text('preflight_failed\n')
        state.update(state='failed',error=repr(e),observed_at=time.time())
        write_json(out/'status.json',state)
        raise


if __name__=='__main__':
    main()
