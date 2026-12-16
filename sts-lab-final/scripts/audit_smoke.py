"""Audit actual updates, saved state, resume counters, and independent evaluation."""
import json
import math
import os
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
os.environ['STSLAB_DOTNET']=json.loads((ROOT/'artifacts/local-runtime.json').read_text())['dotnet']
sys.path.insert(0,str(ROOT/'runtime/alphadefect-v0.114.0/python'))
import torch
from sts2rl.model import PolicyValueNet,ModelConfig


def finite_tree(value):
    if torch.is_tensor(value):return bool(torch.isfinite(value).all())
    if isinstance(value,dict):return all(finite_tree(v) for v in value.values())
    if isinstance(value,(list,tuple)):return all(finite_tree(v) for v in value)
    if isinstance(value,float):return math.isfinite(value)
    return True


def main():
    torch.set_num_threads(4)
    run=ROOT/'runs/ironclad-smoke'
    old=torch.load(ROOT/'artifacts/checkpoints/ironclad-smoke-v4.pt',map_location='cpu',weights_only=False)
    new=torch.load(run/'latest.pt',map_location='cpu',weights_only=False)
    assert old['version']==4 and new['version']==6
    assert new['total_steps']>old['total_steps']>=32768
    for blob in [old,new]:
        for key in ['state','opt','muon','fh_opt','fh_sd','ema']:
            assert key in blob and finite_tree(blob[key]),key
    torch.manual_seed(old['config']['seed'])
    initial=PolicyValueNet(ModelConfig(**old['config']['model']))
    names=dict(initial.named_parameters())
    changed=[n for n,p in names.items() if not torch.equal(p.detach(),old['state'][n])]
    changed_resume=[n for n in names if not torch.equal(old['state'][n],new['state'][n])]
    assert any(n.startswith('cand_mlp.') for n in changed)
    assert any(n.startswith('cand_mlp_m.') for n in changed)
    assert any(n.startswith('enc.') for n in changed) or len(changed)>100
    assert len(changed_resume)>100
    counters={}
    for opt in ['opt','fh_opt']:
        counts=[]
        for key,v in old[opt]['state'].items():
            a=int(v.get('step',0));b=int(new[opt]['state'][key].get('step',0))
            assert b>=a,(opt,key,a,b)
            if b>a:counts.append(b-a)
        assert counts
        counters[opt]={'states':len(new[opt]['state']),'advanced_states':len(counts),
                       'min_step_increment':min(counts),'max_step_increment':max(counts)}
    assert old['muon']['buf'].keys()==new['muon']['buf'].keys()
    muon_changed=sum(not torch.equal(old['muon']['buf'][k],new['muon']['buf'][k]) for k in old['muon']['buf'])
    inactive_muon=[]
    for k in old['muon']['buf']:
        if torch.equal(old['muon']['buf'][k],new['muon']['buf'][k]):
            assert k.startswith('phi_mlp.') and old['config']['phi_coef']==0
            assert torch.count_nonzero(new['muon']['buf'][k])==0
            assert torch.equal(old['state'][k],new['state'][k])
            inactive_muon.append(k)
    assert muon_changed+len(inactive_muon)==44 and muon_changed>0
    rows=[json.loads(s) for s in (run/'log.jsonl').read_text().splitlines()]
    assert [r['version'] for r in rows]==list(range(1,7))
    assert finite_tree(rows)
    assert sum(r['nan_skipped'] for r in rows)==0
    assert sum(r['stuck'] for r in rows)==0
    assert all(r['health']['grad_norm']>0 for r in rows)
    assert all(0<r['macro_frac']<1 for r in rows)
    practice=sum(v[2] for r in rows for k,v in r['cur'].items() if k not in ['run','mid'])
    full=sum(v[2] for r in rows for k,v in r['cur'].items() if k in ['run','mid'])
    assert full>0 and practice>0
    evaluations=[json.loads(s) for p in (ROOT/'artifacts/eval-smoke-v4').glob('runs_s*.jsonl') for s in p.read_text().splitlines()]
    assert len(evaluations)==8 and len({r['seed'] for r in evaluations})==8
    assert all(r['asc']==10 and r['character']=='IRONCLAD' and not r['stuck'] for r in evaluations)
    resume_log=(ROOT/'artifacts/train-smoke-resume.console.log').read_text()
    assert '从检查点继续：版本 4' in resume_log and '动量接着检查点里的 44 个' in resume_log
    assert '未来读数头：优化器接着检查点里的' in resume_log
    report={'status':'passed','smoke':{'updates':old['version'],'steps':old['total_steps'],
             'changed_parameter_tensors_vs_seeded_initialization':len(changed)},
            'resume':{'version_before':old['version'],'version_after':new['version'],
                      'steps_after':new['total_steps'],'changed_parameter_tensors':len(changed_resume),
                      'optimizer_counters':counters,'muon_buffers_advanced':muon_changed,
                      'inactive_muon_parameters':inactive_muon},
            'data':{'full_run_fresh_steps':full,'practice_fresh_steps':practice,
                    'macro_fraction_range':[min(r['macro_frac'] for r in rows),max(r['macro_frac'] for r in rows)]},
            'nan_skipped':0,'stuck':0,'nonfinite_parameters_or_optimizer':False,
            'evaluation':{'runs':8,'wins':sum(r['win'] for r in evaluations),'stuck':0,
                          'mean_floor':sum(r['floor'] for r in evaluations)/8},
            'resume_scope':'model, Adam, Muon, future-head optimizer, EMA, counters; live environments/RNG trajectories restart as upstream'}
    (ROOT/'artifacts/smoke-resume-audit.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(report,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
