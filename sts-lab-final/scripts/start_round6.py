"""Tmux-owned smoke -> explicit evidence review -> baseline -> formal workflow.

Preflight review is written by the executing agent after inspecting the real
smoke, not a new request for user authorization. Never overwrite run folders.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from lab import ROOT,write_json
from long_run import read,sha

PLAN=ROOT/'configs/ironclad-round6-plan.json'
OUT=ROOT/'artifacts/a10-round6-launch'
DRIVER=ROOT/'scripts/three_gpu.py'


def main():
    OUT.mkdir(exist_ok=False)
    state={'state':'starting','time':time.time(),'pid':os.getpid(),'plan_sha256':sha(PLAN),
           'launcher_sha256':sha(Path(__file__)),'tmux_session':'sts-a10-round6','stages':[]}
    write_json(OUT/'status.json',state)
    def stage(name,args):
        assert sha(PLAN)==state['plan_sha256'],'Plan changed during workflow'
        entry={'name':name,'started_at':time.time()};state['state']=name;state['stages'].append(entry)
        log=OUT/(name+'.console.log');entry['console']=str(log)
        with log.open('w') as f:
            proc=subprocess.Popen([sys.executable,'-u',str(DRIVER),*args],cwd=ROOT,stdout=f,stderr=subprocess.STDOUT,start_new_session=True)
            entry['pid']=proc.pid;write_json(OUT/'status.json',state)
            print(json.dumps({'stage':name,'pid':proc.pid,'console':str(log)}),flush=True)
            try:
                last=0
                while proc.poll() is None:
                    if time.time()-last>=60:
                        print(json.dumps({'stage':name,'elapsed_seconds':round(time.time()-entry['started_at'])}),flush=True);last=time.time()
                    time.sleep(5)
            except BaseException:
                if proc.poll() is None:os.killpg(proc.pid,signal.SIGTERM)
                raise
        entry.update(returncode=proc.returncode,ended_at=time.time());write_json(OUT/'status.json',state)
        if proc.returncode:raise RuntimeError(f'{name} failed; inspect {log}')
    try:
        stage('prepare-smoke',['prepare','--plan',str(PLAN),'--name','a10-round6-smoke','--mode','smoke'])
        stage('smoke',['run','--name','a10-round6-smoke'])
        proof=ROOT/'artifacts/a10-round6-smoke/audit.json'
        assert read(proof)['audit']=='passed'
        state['state']='awaiting_preflight_review';write_json(OUT/'status.json',state)
        print('Smoke complete; waiting for recorded preflight evidence review.',flush=True)
        deadline=time.time()+7200
        review=OUT/'preflight-reviewed.json'
        while not review.exists():
            if time.time()>deadline:raise TimeoutError('Preflight review not recorded; formal training not started')
            time.sleep(5)
        r=read(review);assert r['state']=='passed' and r['smoke_sha256']==sha(proof) and r['plan_sha256']==sha(PLAN)
        stage('baseline',['baseline','--plan',str(PLAN),'--name','a10-round6'])
        stage('prepare-formal',['prepare','--plan',str(PLAN),'--name','a10-round6','--mode','formal',
                               '--preflight',str(proof),'--baseline',str(ROOT/'artifacts/eval-a10-round6-baseline/audit.json')])
        stage('formal',['run','--name','a10-round6'])
        state.update(state='completed',ended_at=time.time());print('Formal training and evaluation completed.',flush=True)
    except BaseException as exc:
        state.update(state='needs_review',error=repr(exc),ended_at=time.time());raise
    finally:write_json(OUT/'status.json',state)


if __name__=='__main__':main()
