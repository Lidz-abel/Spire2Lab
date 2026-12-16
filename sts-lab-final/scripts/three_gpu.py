"""Three independent PPO learners; serial evaluations use only released GPUs.

Isolated from round5's frozen driver. `plan` is read-only and uses no CUDA.
Real GPU smoke/baseline/run commands must be invoked explicitly later.
"""
from __future__ import annotations
import argparse
from contextlib import ExitStack
import fcntl
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import re
import signal
import shutil
import subprocess
import sys
import time

from lab import ROOT, RUNTIME, engine_dll, require_engine, write_json
from long_run import read, sha, checkpoint_info, freeze, launch, evaluate_result, paired_outcomes
from monitor import read_lines
from audit_round6_stages import audit_run


SCHEMA = 1
PROTECTED = {'run_dir','actors','envs_per_actor','learner_device','actor_device','seed','total_steps','save_every'}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def validate_plan(p, ready=False):
    require(p.get('schema')==SCHEMA,'Unsupported three-GPU plan schema')
    arms=p.get('arms',[]);names=[a['name'] for a in arms]
    require(len(arms)==3 and len(set(names))==3,'Exactly three distinct arms required')
    require(all(re.fullmatch(r'[a-z0-9_-]+',n) and n!='parent' for n in names),'Invalid/reserved arm name')
    require([a['device'] for a in arms]==['cuda:0','cuda:1','cuda:2'],'Assign exactly logical CUDA 0/1/2, one per arm')
    require(all(isinstance(a['seed'],int) and a['seed']>=0 for a in arms),'Explicit nonnegative seeds required')
    require(all(not (set(a.get('overrides',{})) & PROTECTED) for a in arms),'Override cannot replace orchestration settings')
    require(sorted(p['tie_break_order'])==sorted(names),'Declare a complete deterministic tie-break order')
    require(p['actors_per_arm']==2 and p['envs_per_actor']==16,'This audited configuration requires 2 x 16 environments per arm')
    for k in ['added_steps','baseline_runs','milestone_runs','final_runs','confirmation_runs']:
        require(isinstance(p[k],int) and p[k]>0,f'{k} must be positive integer')
    for k in ['train_hours','eval_hours','smoke_hours']:
        require(isinstance(p[k],(int,float)) and math.isfinite(p[k]) and p[k]>0,f'Invalid {k}')
    ms=p['milestones_added'];require(ms==sorted(set(ms)) and all(isinstance(n,int) and 0<n<p['added_steps'] for n in ms),'Invalid milestone budgets')
    require(0<p['target_win_rate']<1,'Invalid win-rate target')
    require(p['baseline_runs']>=max(p['final_runs'],p['milestone_runs']),'Baseline must cover the paired validation seeds')
    if ready:
        require(p.get('status')=='ready','Draft plan cannot prepare or launch; choose parent and arm settings first')
        parent=p.get('parent',{})
        require(isinstance(parent.get('checkpoint'),str) and Path(parent['checkpoint']).is_absolute(),'Explicit absolute frozen parent checkpoint required')
        require(isinstance(parent.get('sha256'),str) and re.fullmatch(r'[0-9a-f]{64}',parent['sha256']),'Parent SHA256 required')
        require(isinstance(parent.get('version'),int) and isinstance(parent.get('total_steps'),int),'Parent version and steps required')
    return p


def preview(p):
    validate_plan(p)
    return {'mode':'read_only_plan','launchable':False,'plan_status':p.get('status'),
            'missing_before_launch':['Explicit frozen parent and ready plan','Actual three-GPU eight-update smoke','Frozen parent baseline','No other active GPU experiment'],
            'arms':[{'name':a['name'],'device':a['device'],'seed':a['seed'],'environments':32,'added_steps':p['added_steps']} for a in p['arms']],
            'environment_processes':96,'ddp':False,
            'evaluation_policy':'Queue frozen milestones; evaluate serially only after a training process and its engines have exited. No pause, sharing or preemption.'}


def source_hashes():
    paths=[Path(__file__),*(ROOT/'scripts'/n for n in ['lab.py','long_run.py','monitor.py','audit_curriculum.py','audit_round6_stages.py'])]
    paths += [RUNTIME/'python/sts2rl'/n for n in ['actor.py','curriculum.py','train.py','curriculum_audit.py','target_audit.py']]
    return {str(p.relative_to(ROOT)):sha(p) for p in paths}


def unchanged(state):
    require(all(sha(ROOT/p)==h for p,h in state['source_hashes'].items()),'Source changed after preparation')
    require(sha(engine_dll())==state['engine_sha256'],'Engine changed after preparation')
    require(sha(state['parent_checkpoint'])==state['parent']['sha256'],'Frozen parent changed')


def competing_processes():
    """Read-only guard; never signal or modify another experiment."""
    found=[]
    for path in Path('/proc').iterdir():
        if not path.name.isdigit() or int(path.name)==os.getpid():continue
        try:
            raw=(path/'cmdline').read_bytes().split(b'\0');args=[s.decode(errors='replace') for s in raw if s]
            if not args or (path/'stat').read_text().split()[2]=='Z':continue
            # Match argv tokens, not shell command text or this guard's own source.
            scripts={Path(a).name for a in args[:4]}
            worker='train_defect.py' in scripts or ('ability_test.py' in scripts and any(a.startswith('cuda:') for a in args))
            driver=bool(scripts & {'run_experiment.py','run_round4.py'}) or ('long_run.py' in scripts and 'run' in args) or ('three_gpu.py' in scripts and any(a in args for a in ['run','baseline']))
            if worker or driver:found.append({'pid':int(path.name),'argv':args})
        except (OSError,IndexError):pass
    return found


def ensure_idle():
    busy=competing_processes()
    require(not busy,'Other GPU training/evaluation is active; refusing launch: '+str([p['pid'] for p in busy]))
    query=subprocess.run(['nvidia-smi','--query-compute-apps=pid','--format=csv,noheader,nounits'],capture_output=True,text=True,timeout=10)
    require(query.returncode==0,'Cannot verify exclusive GPU availability')
    lines=[s.strip() for s in query.stdout.splitlines() if s.strip()]
    require(not any(s.isdigit() for s in lines),'GPU compute processes are already active; refusing to share devices')
    if lines:
        # An unavailable physical adapter may emit [N/A], although CUDA exposes
        # three healthy adapters. Resolve actual CUDA UUIDs, never blindly drop
        # unknown rows or assume physical GPU indices equal logical indices.
        require(all(s=='[N/A]' for s in lines),'Unrecognized GPU process status')
        py=read(ROOT/'artifacts/local-runtime.json')['python']
        code='import json,torch;torch.cuda.init();print(json.dumps([str(torch.cuda.get_device_properties(i).uuid) for i in range(torch.cuda.device_count())]))'
        probe=subprocess.run([py,'-c',code],capture_output=True,text=True,timeout=30)
        require(probe.returncode==0,'Cannot resolve available CUDA devices')
        ids=json.loads(probe.stdout)
        require(isinstance(ids,list) and len(ids)==3 and len(set(ids))==3,'Expected exactly three usable CUDA devices')
        require(all(isinstance(u,str) and re.fullmatch(r'(GPU-)?[0-9a-fA-F-]{36}',u) for u in ids),'Invalid CUDA device UUID')
        ids=[u if u.startswith('GPU-') else 'GPU-'+u for u in ids]
        selected=subprocess.run(['nvidia-smi','-i',','.join(ids),'--query-compute-apps=pid','--format=csv,noheader,nounits'],capture_output=True,text=True,timeout=10)
        require(selected.returncode==0,'Cannot inspect usable CUDA devices')
        require(not selected.stdout.strip(),'GPU compute processes or unknown status on usable devices; refusing launch')


def engines_alive(run):
    target=str(Path(run)/'engine.log');count=0
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit():continue
        try:
            if b'Sts2Headless.dll' in (proc/'cmdline').read_bytes() and os.readlink(proc/'fd/2')==target:count+=1
        except OSError:pass
    return count


def check_parent(p):
    require_engine(read(ROOT/'artifacts/local-runtime.json'))
    info=checkpoint_info(p['parent']['checkpoint'],verify=True)
    require(all(info[k]==p['parent'][k] for k in ['sha256','version','total_steps']),'Parent identity mismatch')
    for a in p['arms']:
        require(not (set(a.get('overrides',{}))-set(info['config'])),'Unknown training override')
        cfg={**info['config'],**a.get('overrides',{})}
        require(not any(cfg.get(k) for k in ['explore_probs','combat_explore','train_bonus_hp','chain_problems','search_collect_rooms','solver_share']),'This experiment permits learned policy only, no external curriculum bank or action overrides')
        require(not cfg.get('macro_cross_segment') and cfg.get('combat_value_frac',1)==1,'Unsupported telemetry trajectory transformation')
    return info


def outcomes(job):
    folder=Path(job['out'])
    rows=[json.loads(line) for f in folder.glob('runs_s*.jsonl') for line in f.read_text().splitlines()]
    data={r['seed']:bool(r['win']) for r in rows}
    require(len(rows)==len(data)==job['runs'],'Incomplete/duplicate evaluation rows')
    require(set(data)=={f"{job['seed_prefix']}{i:04d}" for i in range(job['runs'])},'Evaluation seed membership mismatch')
    require(read(folder/'eval-manifest.json').get('weights')=='raw','Expected raw policy evaluation')
    require(sha(folder/'checkpoint.pt')==job['sha256'],'Frozen evaluation checkpoint mismatch')
    return data


def job_for(state, arm, phase, snapshot, runs, prefix, priority):
    require(not any(j['arm']==arm and j['phase']==phase for j in state['evaluations']),'Duplicate evaluation job')
    job={**snapshot,'arm':arm,'phase':phase,'runs':runs,'seed_prefix':prefix,'priority':priority,'state':'queued',
         'engine_sha256':state['engine_sha256'],'out':str(ROOT/'artifacts'/f'eval-{state["name"]}-{arm}-{phase}')}
    state['evaluations'].append(job)
    return job


def prepare(name, plan_path, mode, preflight=None, baseline=None):
    require(re.fullmatch(r'[a-z0-9_-]+',name),'Invalid experiment name')
    require(mode in ('smoke','formal'),'Invalid run mode')
    p=validate_plan(read(plan_path),ready=True);identity=fingerprint(p)
    out=ROOT/'artifacts'/name
    require(not out.exists() and all(not (ROOT/'runs'/f'{name}-{a["name"]}').exists() for a in p['arms']),'Existing experiment; inspect rather than overwrite')
    info=check_parent(p);sources=source_hashes();engine=sha(engine_dll())
    if mode=='formal':
        audit=read(preflight) if preflight else {};base=read(baseline) if baseline else {}
        require(audit.get('audit')=='passed' and audit.get('mode')=='smoke','Passed three-GPU smoke audit required')
        require(audit.get('overlap_seconds',0)>0 and audit.get('resources',{}).get('samples',0)>=3,'Smoke must prove concurrent execution and sampled resource usage')
        require(audit.get('fingerprint')==identity and audit.get('source_hashes')==sources and audit.get('engine_sha256')==engine,'Smoke plan/source/engine differs')
        require(len(audit.get('arms',[]))==3 and all(a['updates']==8 and a['curriculum']['archive_verified'] for a in audit['arms']),'Smoke must prove eight updates and closed archives for all three arms')
        require(base.get('audit')=='passed' and base.get('fingerprint')==identity and base.get('engine_sha256')==engine,'Matching baseline audit required')
        require(base['job']['sha256']==info['sha256'] and base['job']['runs']==p['baseline_runs'],'Baseline identity/count mismatch')
        evaluate_result(base['job']);outcomes(base['job'])
    out.mkdir(parents=True)
    parent=out/'parent.pt'
    shutil.copyfile(p['parent']['checkpoint'],parent);require(sha(parent)==info['sha256'],'Parent copy mismatch')
    state={'schema':SCHEMA,'name':name,'state':'prepared','mode':mode,'proposal':p,'fingerprint':identity,
           'parent':{k:info[k] for k in ['version','total_steps','sha256','optimizer_steps']},'parent_checkpoint':str(parent),
           'source_hashes':sources,'engine_sha256':engine,'arms':[],'evaluations':[],
           'validation_prefix':f'STSLAB_{name.upper()}_VALID_', 'confirmation_prefix':f'STSLAB_{name.upper()}_CONFIRM_',
           'baseline_audit':str(Path(baseline).resolve()) if baseline else None,
           'final_confirmation':{'state':'disabled_smoke' if mode=='smoke' else 'waiting_for_all_finals'},'events':[]}
    # Baseline and validation use exactly the same prefix, independent of smoke name.
    if mode=='formal':state['validation_prefix']=base['job']['seed_prefix']
    for a in p['arms']:
        run=ROOT/'runs'/f'{name}-{a["name"]}';run.mkdir(parents=True)
        cfg={**info['config'],**a.get('overrides',{}),'run_dir':str(run),'actors':2,'envs_per_actor':16,
             'learner_device':a['device'],'actor_device':a['device'],'seed':a['seed'],'save_every':1 if mode=='smoke' else 8}
        added=8*cfg['batch_steps'] if mode=='smoke' else p['added_steps'];cfg['total_steps']=info['total_steps']+added
        shutil.copyfile(parent,run/'latest.pt');require(sha(run/'latest.pt')==info['sha256'],'Arm parent copy mismatch')
        config=out/f'{a["name"]}-config.json';write_json(config,cfg);write_json(run/'launch-config.json',info['config'])
        write_json(run/'status.json',{'version':info['version'],'total_steps':info['total_steps']})
        write_json(run/'branch-provenance.json',{'parent_checkpoint':str(parent),'parent_sha256':info['sha256'],
                  'seed':a['seed'],'snapshot_pools_restored':False,'changes':{k:[info['config'].get(k),v] for k,v in cfg.items() if info['config'].get(k)!=v}})
        state['arms'].append({'name':a['name'],'device':a['device'],'run':str(run),'config':str(config),
             'config_sha256':sha(config),'parent':state['parent'],'target_steps':cfg['total_steps'],'state':'prepared','milestones':{}})
    write_json(out/'plan.json',state);write_json(out/'status.json',state)
    return state


def free_device(state, children, active):
    """A CUDA lease lasts until learner exit AND native engine cleanup."""
    occupied={a['device'] for a in state['arms'] if children[a['name']].poll() is None or engines_alive(a['run'])}
    if active:occupied.add(active[1]['device'])
    return next((a['device'] for a in state['arms'] if a['device'] not in occupied),None)


def choose_confirmation(state):
    status=state['final_confirmation']
    if status['state']!='waiting_for_all_finals':return
    finals=[j for j in state['evaluations'] if j['phase']=='final' and j['state']=='completed']
    names={a['name'] for a in state['arms']}
    if len(finals)!=3 or {j['arm'] for j in finals}!=names:return
    require(all(a['state']=='trained' and a['final_checkpoint']['total_steps']>=a['target_steps'] for a in state['arms']),'Incomplete training cannot select a winner')
    if not any(j['result']['wins'] for j in finals):status['state']='skipped_zero_final_wins';return
    order=state['proposal']['tie_break_order']
    winner=min(finals,key=lambda j:(-j['result']['wins'],order.index(j['arm'])))
    snap={k:winner[k] for k in ['checkpoint','sha256','version','total_steps']}
    n=state['proposal']['confirmation_runs'];prefix=state['confirmation_prefix']
    job_for(state,winner['arm'],'confirmation',snap,n,prefix,-2)
    snap={k:state['parent'][k] for k in ['sha256','version','total_steps']};snap['checkpoint']=state['parent_checkpoint']
    job_for(state,'parent','confirmation',snap,n,prefix,-2)
    status.update(state='scheduled',selected_arm=winner['arm'],selected_sha256=winner['sha256'],parent_sha256=state['parent']['sha256'])


def stop_owned(state, children, active, reason):
    for arm in state['arms']:
        proc=children.get(arm['name'])
        if proc is not None:
            if proc.poll() is None:
                (Path(arm['run'])/'STOP_REQUEST').write_text(reason+'\n')
                arm.update(state='stopping',stop_requested_reason=reason)
            elif arm['state']!='trained':arm.update(state='failed',returncode=proc.returncode)
    if active:
        proc,job=active
        if proc.poll() is None:
            os.killpg(proc.pid,signal.SIGTERM)
            try:proc.wait(timeout=15)
            except subprocess.TimeoutExpired:os.killpg(proc.pid,signal.SIGKILL);proc.wait()
        job.update(state='aborted',reason=reason,returncode=proc.returncode)
    for job in state['evaluations']:
        if job['state']=='queued':job.update(state='cancelled',reason=reason)


def eval_command(job, device):
    return [sys.executable,str(ROOT/'scripts/lab.py'),'eval','--ckpt',job['checkpoint'],'--out',job['out'],
            '--runs',str(job['runs']),'--seed-prefix',job['seed_prefix'],'--device',device,'--envs','8']


def verify_arm(arm, smoke=False):
    run=Path(arm['run'])
    # Final verification reads the entire closed log, not the dashboard's 8-MiB tail.
    rows=[json.loads(line) for line in (run/'log.jsonl').read_text().splitlines() if line.strip()]
    require(rows and all(isinstance(r,dict) for r in rows),'Missing/malformed training log')
    require([r['version'] for r in rows]==list(range(arm['parent']['version']+1,rows[-1]['version']+1)),'Noncontiguous updates')
    require(not any(r.get('nan_skipped') or r.get('stuck') or r.get('stale_steps') for r in rows),'Unhealthy training update')
    for r in rows:
        targets=r.get('health',{}).get('targets',{}).get('groups',{}).get('all',{})
        require(targets.get('n')==r['curriculum_audit']['accepted_steps'],'Missing/misaligned accepted target statistics')
        require(targets.get('nonfinite')==0,'Nonfinite selected PPO value target')
    if smoke:require(len(rows)==8,'Smoke requires exactly eight updates')
    info=checkpoint_info(run/'latest.pt',verify=True)
    require(info['total_steps']>=arm['target_steps'],'Decision budget not met')
    require((info['version'],info['total_steps'])==(rows[-1]['version'],rows[-1]['total_steps']),'Checkpoint/log mismatch')
    session=read(run/'monitor-session.json');require(session.get('state')=='completed' and session.get('returncode')==0,'Launcher did not finish cleanly')
    require(not engines_alive(run),'Native engines still alive')
    import torch
    torch.set_num_threads(2)
    require(sha(arm['config'])==arm['config_sha256'],'Config changed during training')
    cfg=read(arm['config']);new=torch.load(run/'latest.pt',map_location='cpu',weights_only=False)
    parent=torch.load(read(run/'branch-provenance.json')['parent_checkpoint'],map_location='cpu',weights_only=False)
    require(all(g['lr']==cfg['lr'] for g in new['opt']['param_groups']) and new['muon']['lr']==cfg['muon_lr'],'Optimizer LR mismatch')
    require(all(g['lr']==cfg['fh_lr'] for g in new['fh_opt']['param_groups']),'Future-head LR mismatch')
    for opt in ['opt','fh_opt']:
        ds=[int(new[opt]['state'][k]['step'])-int(v['step']) for k,v in parent[opt]['state'].items() if 'step' in v]
        require(min(ds)>=0 and max(ds)>0,'Optimizer counters not advanced')
    changed=sum(not torch.equal(v,parent['state'][k]) for k,v in new['state'].items());require(changed>100,'No meaningful weight update')
    curriculum=audit_run(run,final=True)
    require(curriculum['accepted_steps']==info['total_steps']-arm['parent']['total_steps'],'Accepted decision accounting mismatch')
    seconds=rows[-1]['time']-rows[0]['time']
    return {'name':arm['name'],'updates':len(rows),'checkpoint':{k:v for k,v in info.items() if k!='config'},
            'changed_parameter_tensors':changed,'effective_sps':(rows[-1]['total_steps']-rows[0]['total_steps'])/seconds if seconds>0 else None,
            'curriculum':curriculum}


def resource_evidence(state):
    sessions=[read(Path(a['run'])/'monitor-session.json') for a in state['arms']]
    overlap=min(s['ended_at'] for s in sessions)-max(s['started_at'] for s in sessions)
    require(overlap>0,'No measured three-learner concurrency')
    rows,_=read_lines(ROOT/'artifacts/monitor-resources.jsonl',100000)
    rows=[r for r in rows if max(s['started_at'] for s in sessions)<=r['time']<=min(s['ended_at'] for s in sessions)]
    require(len(rows)>=3,'Insufficient monitor resource samples during concurrent training')
    gpu={}
    for r in rows:
        for g in r.get('gpus',[]):
            if g.get('used_gib') is not None:gpu[str(g['index'])]=max(gpu.get(str(g['index']),0),g['used_gib'])
    resources={'samples':len(rows),'scope':'Whole-machine samples during three-learner overlap, not instantaneous peaks',
               'max_ram_used_gib':max(r['ram_used_gib'] for r in rows),'gpu_sampled_max_used_gib':gpu}
    return overlap,resources


def final_report(state):
    require(all(a['state']=='trained' for a in state['arms']),'Training incomplete')
    results=[verify_arm(a,state['mode']=='smoke') for a in state['arms']]
    require(all(j['state']=='completed' for j in state['evaluations']),'Evaluations incomplete')
    comparisons={};data={};baseline_comparisons={};base_result=None
    for job in state['evaluations']:
        job['result']=evaluate_result(job);data[(job['phase'],job['arm'])]=outcomes(job)
    if state['mode']=='formal':
        base=read(state['baseline_audit']);base_result=evaluate_result(base['job']);base_data=outcomes(base['job'])
        require(base['job']['sha256']==state['parent']['sha256'],'Baseline parent changed')
        for job in state['evaluations']:
            if job['phase']!='confirmation':
                values=data[(job['phase'],job['arm'])]
                baseline_comparisons[job['arm']+'/'+job['phase']]=paired_outcomes(values,{seed:base_data[seed] for seed in values})
        names={a['name'] for a in state['arms']}
        require({a for phase,a in data if phase=='final'}==names,'Missing final three-arm evaluation')
        for x,y in itertools.combinations(state['proposal']['tie_break_order'],2):
            comparisons[x+' vs '+y]=paired_outcomes(data[('final',x)],data[('final',y)])
        conf=state['final_confirmation']
        if conf['state']=='skipped_zero_final_wins':
            require(not any(j['result']['wins'] for j in state['evaluations'] if j['phase']=='final'),'Confirmation incorrectly skipped')
        if conf['state']=='scheduled':
            winner=min((j for j in state['evaluations'] if j['phase']=='final'),key=lambda j:(-j['result']['wins'],state['proposal']['tie_break_order'].index(j['arm'])))
            require(winner['arm']==conf['selected_arm'],'Final selection changed during confirmation')
            selected=next(j for j in state['evaluations'] if j['phase']=='confirmation' and j['arm']==conf['selected_arm'])
            parent=next(j for j in state['evaluations'] if j['phase']=='confirmation' and j['arm']=='parent')
            require(selected['sha256']==conf['selected_sha256'] and parent['sha256']==conf['parent_sha256'],'Confirmation identities changed')
            paired=paired_outcomes(data[('confirmation',conf['selected_arm'])],data[('confirmation','parent')])
            need=math.ceil(state['proposal']['target_win_rate']*selected['runs'])
            conf.update(state='completed',paired=paired,required_wins=need,target_reached=selected['result']['wins']>=need)
        require(conf['state'] in ['completed','skipped_zero_final_wins'],'Confirmation incomplete')
    unchanged(state)
    overlap,resources=resource_evidence(state)
    return {'audit':'passed','overlap_seconds':overlap,'resources':resources,'mode':state['mode'],'time':time.time(),'fingerprint':state['fingerprint'],
            'source_hashes':state['source_hashes'],'engine_sha256':state['engine_sha256'],'arms':results,
            'baseline':base_result,'paired_with_baseline':baseline_comparisons,
            'evaluations':state['evaluations'],'final_pairwise_comparisons':comparisons,'confirmation':state['final_confirmation'],
            'limitations':['Development validation/confirmation; reserve course holdout.','Three candidate comparisons are exploratory; confirmation compares only frozen selected candidate against parent.','Smoke weights are never formal parents.']}


def run(name):
    require(re.fullmatch(r'[a-z0-9_-]+',name),'Invalid experiment name')
    out=ROOT/'artifacts'/name;state=read(out/'status.json')
    require(state.get('state')=='prepared','Only a new prepared experiment may run; inspect existing processes')
    require(state==read(out/'plan.json'),'Prepared state differs from immutable prepared plan')
    ensure_idle();unchanged(state)
    locks=ExitStack()
    try:
        lock=locks.enter_context((out/'driver.lock').open('a'));fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        # Shared lease prevents simultaneous new drivers; legacy jobs are checked read-only above.
        lease=locks.enter_context((ROOT/'artifacts/three-gpu.execution.lock').open('a'));fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BaseException:
        locks.close();raise
    children={};active=None;start=time.time();p=state['proposal']
    state.update(state='running',started_at=start,driver_pid=os.getpid(),
                 training_deadline=start+3600*(p['smoke_hours'] if state['mode']=='smoke' else p['train_hours']),
                 evaluation_deadline=start+3600*(p['smoke_hours'] if state['mode']=='smoke' else p['train_hours']+p['eval_hours']))
    try:
        write_json(out/'status.json',state)
        for arm in state['arms']:
            require(sha(arm['config'])==arm['config_sha256'],'Config changed after prepare')
            env={**os.environ,'STSLAB_CURRICULUM_AUDIT':'1','STSLAB_TRAIN_DEADLINE':str(state['training_deadline'])}
            cmd=[sys.executable,str(ROOT/'scripts/lab.py'),'train','--config',arm['config'],'--run-dir',arm['run'],'--resume','--note','Three independent GPU learners; exclusive device scheduling']
            proc=launch(cmd,out/f'{arm["name"]}-train.console.log',env);children[arm['name']]=proc
            arm.update(state='training',launcher_pid=proc.pid)
        while True:
            now=time.time()
            if (out/'STOP_REQUEST').exists():raise RuntimeError('Experiment stop requested')
            for arm in state['arms']:
                proc=children[arm['name']]
                if arm['state']!='training':continue
                rows,bad=read_lines(Path(arm['run'])/'log.jsonl',100000)
                require(not bad and not any(r.get('nan_skipped') or r.get('stuck') for r in rows),'Malformed/nonfinite/stuck training update')
                if rows:arm['progress']={k:rows[-1].get(k) for k in ['version','total_steps','sps','time','stuck','nan_skipped']}
                if proc.poll() is not None:
                    require(proc.returncode==0,f'{arm["name"]} learner failed')
                    if engines_alive(arm['run']):
                        arm.setdefault('draining_since',now);require(now-arm['draining_since']<60,'Orphan native engines after learner exit');continue
                    require(rows,'Training produced no updates')
                    info=checkpoint_info(Path(arm['run'])/'latest.pt',verify=True)
                    require(info['total_steps']>=arm['target_steps'],'Training cap expired before full decision budget')
                    arm.update(state='trained',training_ended_at=now,final_checkpoint={k:v for k,v in info.items() if k!='config'})
                    if state['mode']=='formal':
                        snap=freeze(arm,'final',arm['target_steps']);require(snap is not None,'Final snapshot below budget')
                        job_for(state,arm['name'],'final',snap,p['final_runs'],state['validation_prefix'],-1)
                    continue
                if state['mode']=='formal' and rows:
                    for added in p['milestones_added']:
                        phase=f'step{arm["parent"]["total_steps"]+added}'
                        if phase in arm['milestones'] or rows[-1]['total_steps']<arm['parent']['total_steps']+added:continue
                        snap=freeze(arm,phase,arm['parent']['total_steps']+added)
                        if snap:
                            arm['milestones'][phase]=snap
                            job_for(state,arm['name'],phase,snap,p['milestone_runs'],state['validation_prefix'],0)
                require(now<state['training_deadline']+120,'Learner failed to stop after deadline')
            if active and active[0].poll() is not None:
                proc,job=active;require(proc.returncode==0,'Evaluator process failed')
                job['result']=evaluate_result(job);outcomes(job);job.update(state='completed',ended_at=now);active=None
            choose_confirmation(state)
            queued=sorted((j for j in state['evaluations'] if j['state']=='queued'),key=lambda j:j['priority'])
            if active or queued:require(now<state['evaluation_deadline'],'Evaluation budget expired')
            if active is None and queued:
                device=free_device(state,children,None)
                if device is not None:
                    job=queued[0];proc=launch(eval_command(job,device),out/f'{job["arm"]}-{job["phase"]}-eval.console.log')
                    job.update(state='running',device=device,pid=proc.pid,started_at=now);active=(proc,job)
            state['observed_at']=now;write_json(out/'status.json',state)
            if all(a['state']=='trained' for a in state['arms']) and active is None and not any(j['state']=='queued' for j in state['evaluations']):break
            time.sleep(5)
        report=final_report(state);write_json(out/'audit.json',report)
        lines=[f'Three-GPU experiment: {name}',f'Mode: {state["mode"]}. Final audit: passed.',
               'Independent single-GPU PPO learners; no DDP. Development results, not course holdout.','']
        for a in report['arms']:
            lines.append(f'{a["name"]}: {a["updates"]} updates; measured SPS {a.get("effective_sps")}.')
        for j in report['evaluations']:
            r=j['result'];lines.append(f'{j["arm"]}/{j["phase"]}: {r["wins"]}/{r["runs"]}; Wilson95 {r["wilson_95"]}.')
        lines.append('Confirmation: '+json.dumps(report['confirmation'],sort_keys=True))
        (out/'results.txt').write_text('\n'.join(lines)+'\n')
        state.update(state='completed',ended_at=time.time());return report
    except BaseException as exc:
        stop_owned(state,children,active,'three_gpu_driver_failure')
        state.update(state='needs_review',error=repr(exc),ended_at=time.time());raise
    finally:
        try:write_json(out/'status.json',state)
        finally:locks.close()


def baseline(plan_path,name):
    require(re.fullmatch(r'[a-z0-9_-]+',name),'Invalid baseline name')
    p=validate_plan(read(plan_path),ready=True);ensure_idle();info=check_parent(p)
    dest=ROOT/'artifacts'/f'eval-{name}-baseline';require(not dest.exists(),'Baseline exists; inspect instead of overwrite')
    job={'checkpoint':p['parent']['checkpoint'],'sha256':info['sha256'],'version':info['version'],'total_steps':info['total_steps'],
         'out':str(dest),'runs':p['baseline_runs'],'seed_prefix':f'STSLAB_{name.upper()}_VALID_','engine_sha256':sha(engine_dll())}
    with (ROOT/'artifacts/three-gpu.execution.lock').open('a') as lease:
        fcntl.flock(lease,fcntl.LOCK_EX|fcntl.LOCK_NB)
        proc=launch(eval_command(job,'cuda:2'),ROOT/'artifacts'/f'{name}-baseline.console.log')
        try:
            require(proc.wait(timeout=p['eval_hours']*3600)==0,'Baseline process failed')
        except BaseException:
            if proc.poll() is None:
                os.killpg(proc.pid,signal.SIGTERM)
                try:proc.wait(timeout=15)
                except subprocess.TimeoutExpired:os.killpg(proc.pid,signal.SIGKILL);proc.wait()
            raise
    result=evaluate_result(job);outcomes(job)
    report={'audit':'passed','fingerprint':fingerprint(p),'engine_sha256':job['engine_sha256'],'job':job,'result':result}
    write_json(dest/'audit.json',report);return report


def main():
    parser=argparse.ArgumentParser(description=__doc__);sub=parser.add_subparsers(dest='command',required=True)
    for cmd in ['plan','baseline','prepare']:
        q=sub.add_parser(cmd);q.add_argument('--plan',type=Path,required=True)
        if cmd!='plan':q.add_argument('--name',required=True)
        if cmd=='prepare':
            q.add_argument('--mode',choices=['smoke','formal'],required=True);q.add_argument('--preflight',type=Path);q.add_argument('--baseline',type=Path)
    q=sub.add_parser('run');q.add_argument('--name',required=True)
    a=parser.parse_args()
    if a.command=='plan':r=preview(read(a.plan))
    elif a.command=='prepare':r=prepare(a.name,a.plan,a.mode,a.preflight,a.baseline)
    elif a.command=='baseline':r=baseline(a.plan,a.name)
    else:r=run(a.name)
    print(json.dumps(r,ensure_ascii=False,indent=2))

if __name__=='__main__':main()
