"""Prove actual tmux training updates/saves and estimate finish from throughput."""
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from zoneinfo import ZoneInfo
from lab import ROOT,write_json,engine_dll
from long_run import read,sha,checkpoint_info
from inspect_long_run import alive
from audit_curriculum import audit_run


def main():
    out=ROOT/'artifacts/a10-round5';s=read(out/'status.json');e=read(out/'execution.json')
    assert s['state']=='running' and e['state']=='running'
    assert alive(s['driver_pid'],'long_run.py') and alive(e['pid'],'run_experiment.py')
    subprocess.run(['tmux','has-session','-t','sts-a10-round5'],check=True)
    assert sha(engine_dll())==s['engine_sha256']
    assert all(sha(ROOT/p)==h for p,h in e['source_hashes'].items())
    subprocess.run([sys.executable,'scripts/inspect_long_run.py','--name','a10-round5'],cwd=ROOT,stdout=subprocess.DEVNULL,check=True)
    progress=read(out/'progress-audit.json');assert not progress['errors']
    import torch
    torch.set_num_threads(4)
    results=[];finish=[]
    for arm,live in zip(s['arms'],progress['arms']):
        run=Path(arm['run']);assert live['learner_alive'] and live['engine_processes']==32 and live['updates']>=3
        env=Path(f'/proc/{live["learner_pid"]}/environ').read_bytes().split(b'\0')
        assert b'STSLAB_CURRICULUM_AUDIT=1' in env
        cfg=read(arm['config']);parent=Path(read(run/'branch-provenance.json')['parent_checkpoint'])
        assert sha(parent)==arm['parent']['sha256']
        info=checkpoint_info(run/'latest.pt',verify=True)
        assert info['version']>arm['parent']['version'] and info['total_steps']>arm['parent']['total_steps']
        old=torch.load(parent,map_location='cpu',weights_only=False);new=torch.load(run/'latest.pt',map_location='cpu',weights_only=False)
        assert all(g['lr']==cfg['lr'] for g in new['opt']['param_groups']) and new['muon']['lr']==cfg['muon_lr']
        assert sum(not torch.equal(v,old['state'][k]) for k,v in new['state'].items())>100
        assert max(int(v['step'])-int(old['opt']['state'][k]['step']) for k,v in new['opt']['state'].items() if 'step' in v)>0
        assert not cfg['explore_probs'] and not cfg['combat_explore'] and not cfg['train_bonus_hp']
        assert not cfg['chain_problems'] and not cfg['search_collect_rooms'] and not cfg['solver_share']
        audit=audit_run(run);write_json(out/f'launch-curriculum-{arm["name"]}.json',audit)
        assert audit['accepted_by_category']['boss3_chain']>0
        rate=live['steady_effective_sps'];assert rate>0
        finish.append(time.time()+(s['max_cumulative_steps']-live['total_steps'])/rate)
        results.append({**live,'checkpoint':{k:v for k,v in info.items() if k!='config'},
            'chain_fraction':audit['accepted_chain_fraction'],'adam_lr':cfg['lr'],'muon_lr':cfg['muon_lr'],
            'estimated_finish_unix':finish[-1]})
        del old,new
    def fmt(t):return datetime.fromtimestamp(t,ZoneInfo('Asia/Shanghai')).isoformat(timespec='seconds')
    now=time.time();remaining=max(finish)-now
    train_range=[now+.9*remaining,now+1.15*remaining]
    report={'audit':'passed','time':now,'tmux':'sts-a10-round5','state':'training_running_not_completed',
        'started_at_beijing':fmt(s['started_at']),'arms':results,
        'estimated_training_finish_beijing':[fmt(t) for t in train_range],
        'estimated_all_evaluation_finish_beijing':[fmt(train_range[0]+1.2*3600),fmt(train_range[1]+1.5*3600)],
        'training_cap_beijing':fmt(s['training_deadline']),'evaluation_cap_beijing':fmt(s['evaluation_deadline']),
        'estimate_basis':'Per-arm measured effective SPS after the first update; 10% faster to 15% slower range, plus 1.2-1.5h final/confirmation reserve. Not a completion guarantee.',
        'preflight_sha256':sha(ROOT/'artifacts/a10-round5-preflight/audit.json'),'source_hashes':e['source_hashes']}
    write_json(out/'launch-audit.json',report)
    print(json.dumps({k:v for k,v in report.items() if k not in ['arms','source_hashes']},ensure_ascii=False,indent=2))

if __name__=='__main__':main()
