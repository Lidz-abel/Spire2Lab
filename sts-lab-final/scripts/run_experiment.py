"""Preflight-gated named two-arm run, coverage review and final audits."""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import time
from lab import ROOT,RUNTIME,write_json
from long_run import read,sha
from audit_curriculum import audit_run


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--name',required=True);p.add_argument('--parent-plan',type=Path,required=True);p.add_argument('--prepare',action='store_true')
    args=p.parse_args();name=args.name;proposal=read(args.parent_plan)
    out=ROOT/'artifacts'/name
    if (out/'execution.json').exists():raise ValueError('Execution exists; inspect instead of restarting')
    preflight=read(ROOT/f'artifacts/{name}-preflight/audit.json')
    base=read(ROOT/f'artifacts/eval-{name}-baseline/audit.json')
    assert preflight.get('state')=='passed' and base.get('audit')=='passed'
    assert len(preflight['results'])==2 and all(r['updates']==8 for r in preflight['results'])
    assert all(r['curriculum']['archive_verified'] for r in preflight['results'])
    assert {r['name'] for r in preflight['results']}=={a['name'] for a in proposal['arms']}
    assert preflight['engine_sha256']==base['job']['engine_sha256']==proposal['environment_sha256']
    assert all(arm['parent_sha256']==preflight['parent_sha256']==base['job']['sha256'] for arm in proposal['arms'])
    assert all(sha(ROOT/rel)==h for rel,h in preflight['source_hashes'].items()),'Runtime changed after preflight'
    assert read(ROOT/'artifacts/round5-instrumentation-check/audit.json')['state']=='passed'
    if args.prepare:
        d=proposal['recommended_driver_arguments']
        subprocess.run([sys.executable,'scripts/long_run.py','prepare','--name',name,'--parent-plan',str(args.parent_plan),
             '--train-hours',str(d['train_hours']),'--eval-hours',str(d['eval_hours']),
             '--max-steps',str(d['max_steps']),'--milestones',*[str(x) for x in d['milestones']],
             '--milestone-runs',str(d['milestone_runs']),'--final-runs',str(d['final_runs']),
             '--confirm-runs',str(d['confirm_runs'])],cwd=ROOT,check=True)
    plan=read(out/'plan.json');assert plan['engine_sha256']==proposal['environment_sha256']
    assert all(a['parent']['sha256']==preflight['parent_sha256'] for a in plan['arms'])
    files=[ROOT/'scripts'/f for f in ['long_run.py','inspect_long_run.py','lab.py','monitor.py','run_experiment.py','summarize_experiment.py','audit_curriculum.py']]
    files += [ROOT/rel for rel in preflight['source_hashes']]+[args.parent_plan.resolve()]
    source={str(f.relative_to(ROOT)):sha(f) for f in files}
    state={'state':'running','started_at':time.time(),'pid':os.getpid(),'stages':[],
           'source_hashes':source,'preflight_sha256':sha(ROOT/f'artifacts/{name}-preflight/audit.json'),
           'audit_enabled':True,'coverage_reviews':{}}
    write_json(out/'execution.json',state)
    os.environ['STSLAB_CURRICULUM_AUDIT']='1'
    def unchanged():
        assert all(sha(ROOT/f)==h for f,h in source.items()),'Execution source changed; review required'
    try:
        stages=[('driver',['scripts/long_run.py','run','--name',name]),
                ('final-audit',['scripts/inspect_long_run.py','--name',name,'--final']),
                ('summary',['scripts/summarize_experiment.py','--name',name,'--parent-plan',str(args.parent_plan)])]
        for stage_name,cmd in stages:
            unchanged();stage={'name':stage_name,'started_at':time.time()};state['stages'].append(stage)
            with (out/f'{stage_name}.console.log').open('w') as f:
                proc=subprocess.Popen([sys.executable,'-u',*cmd],cwd=ROOT,stdout=f,stderr=subprocess.STDOUT)
                stage['pid']=proc.pid;write_json(out/'execution.json',state)
                while proc.poll() is None:
                    if stage_name=='driver':
                        for arm in plan['arms']:
                            if arm['name'] in state['coverage_reviews']:continue
                            run=Path(arm['run']);s=read(run/'status.json')
                            if s.get('total_steps',0)-arm['parent']['total_steps']>=2_000_000:
                                try:
                                    review=audit_run(run)
                                    review['coverage_warning']=review['accepted_chain_fraction']<.04
                                    write_json(out/f'coverage-2M-{arm["name"]}.json',review)
                                    state['coverage_reviews'][arm['name']]={'state':'reviewed','total_steps':s['total_steps'],
                                         'chain_fraction':review['accepted_chain_fraction'],'warning':review['coverage_warning']}
                                except Exception as e:
                                    (out/'STOP_REQUEST').write_text('curriculum_provenance_review_failed\n')
                                    state['coverage_reviews'][arm['name']]={'state':'failed','error':repr(e)}
                                write_json(out/'execution.json',state)
                    time.sleep(15)
            stage.update(returncode=proc.returncode,ended_at=time.time());write_json(out/'execution.json',state)
            if proc.returncode:raise RuntimeError(f'{stage_name} failed; inspect its console log')
            unchanged()
            if stage_name=='driver':
                for arm in plan['arms']:
                    assert state['coverage_reviews'].get(arm['name'],{}).get('state')=='reviewed'
                    result=audit_run(arm['run'],final=True)
                    write_json(out/f'curriculum-final-{arm["name"]}.json',result)
        state.update(state='completed',ended_at=time.time())
    except BaseException as e:
        state.update(state='needs_review',error=repr(e),ended_at=time.time());raise
    finally:write_json(out/'execution.json',state)

if __name__=='__main__':main()
