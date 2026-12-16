"""Check telemetry provenance/accounting and native frozen-policy parity."""
import copy
import gzip
import json
import os
import random
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace as NS
from lab import ROOT, RUNTIME, require_engine, write_json
from long_run import read, sha


def main():
    settings=read(ROOT/'artifacts/local-runtime.json');require_engine(settings)
    os.environ['STSLAB_DOTNET']=settings['dotnet'];os.environ['STS2_GAME_DIR']=settings['game_dir']
    sys.path.insert(0,str(RUNTIME/'python'))
    import numpy as np
    import torch
    from sts2rl import curriculum_audit as ca
    from sts2rl.actor import Trajectory,potions_held
    from sts2rl.curriculum import SnapshotPools,CombatCurriculum,CurriculumConfig
    from sts2rl.model import ModelConfig,PolicyValueNet,load_state
    from sts2rl.features import Ragged,collate_ragged
    from sts2env import Sts2Env
    from sts2env.protocol import parse
    torch.set_num_threads(2)
    out=ROOT/'artifacts/round5-instrumentation-check';out.mkdir(exist_ok=False)
    report={'state':'running','started_at':time.time()};write_json(out/'audit.json',report)
    with tempfile.TemporaryDirectory() as tmp:
        audit=ca.CurriculumAudit(tmp,0);pools=SnapshotPools(2)
        t=Trajectory(1,1975,{'seed':'R0_AUDIT_UNIT'});audit.begin(t)
        raw={'deck':[{'id':'a'},{'id':'b'}],'current_hp':50,'max_hp':80}
        combat={'act':2,'encounter':'one','room':'Boss','floor':48}
        random.seed(3);np.random.seed(4);torch.manual_seed(5)
        before=(random.getstate(),np.random.get_state(),torch.get_rng_state().clone())
        for hp in [50,50,40]:
            raw['current_hp']=hp
            e=pools.add(combat,json.dumps(raw),next_encounter='two')
            audit.pool_added(pools,e,t,combat)
        assert len(audit.states)==2 and len(audit.decks)==1 and len(audit.sources)==1
        assert audit.evictions['boss2']==1 and len(audit.pools['boss2'])==2
        assert before[0]==random.getstate() and np.array_equal(before[1][1],np.random.get_state()[1])
        assert torch.equal(before[2],torch.get_rng_state())
        # Exercise the actual sampler with identical RNG streams; only metadata differs.
        c=CombatCurriculum.__new__(CombatCurriculum);c.cfg=CurriculumConfig.for_character('IRONCLAD')
        c.rng=np.random.default_rng(123);c.counter=0;c.pq_weight=False;c.loss_power=0
        d=copy.deepcopy(c);clean=[{k:v for k,v in e.items() if k!='_audit_source'} for e in pools.boss[2]]
        for _ in range(50):
            a=c._real(pools.boss[2],'boss',chain=True);b=d._real(clean,'boss',chain=True)
            s=Trajectory(0,1975,a);audit.begin(s)
            assert s.spec==b and '_audit_source' not in s.spec
            h=np.zeros(24,dtype=int)
            o=NS(done=False,stuck=False,header=h,hp=50,max_hp=80,floor=1,extra=None)
            audit.observe(s,o,lambda o:2);h[23]=1;o.hp=20
            audit.observe(s,o,lambda o:0)
            audit.finish(s,NS(stuck=False,hp=0),_==49)
        meta=ca.metadata(s,0)
        stats=ca.accepted(tmp,1976,[{'len':3,'curriculum_audit':meta},
             {'len':4,'curriculum_audit':{**meta,'category':'run','source':None}}],np.array([0,2,4,6]),4)
        assert stats['by_category']=={'boss3_chain':2,'run':2} and stats['chain_fraction']==.5
        with gzip.open(Path(tmp)/'curriculum-audit/accepted-v1976.jsonl.gz','rt') as f:
            rows=[json.loads(x) for x in f]
        assert rows[0]['accepted_steps']==4 and sum(x['accepted_steps'] for x in rows[1:])==4
        audit.close()
        events=[json.loads(x) for x in (Path(tmp)/'curriculum-audit/actor-0.jsonl').read_text().splitlines()]
        assert sum(x['event']=='aborted' for x in events)==1
        assert sum(x['event']=='end' for x in events)==50
        assert sum(x.get('win',False) for x in events if x['event']=='end')==1
        assert read(Path(tmp)/'curriculum-audit/actor-0-summary.json')['closed']
        with gzip.open(Path(tmp)/'curriculum-audit/snapshots-0.jsonl.gz','rt') as f:assert len(list(f))==2
        bad=Trajectory(1,1975,{'seed':'STSLAB_R5_VALID_0000'})
        try:audit.pool_added(pools,e,bad,combat)
        except ValueError:pass
        else:raise AssertionError('Evaluation seed accepted as training origin')
    plan=read(ROOT/'configs/ironclad-round5-plan.json');parent=Path(plan['arms'][0]['parent_checkpoint'])
    blob=torch.load(parent,map_location='cpu',weights_only=False)
    net=PolicyValueNet(ModelConfig(**blob['config']['model'])).eval();load_state(net,blob['state'])
    parity=out/'native';parity.mkdir();audit=ca.CurriculumAudit(parity,0)
    frames=0;games=0;tokens=0
    with (out/'engine.log').open('w') as log,Sts2Env(log=log) as a,Sts2Env(log=log) as b,torch.inference_mode():
        for seed in ['R0_AUDIT_PARITY_01','R0_AUDIT_PARITY_02']:
            spec={'character':'IRONCLAD','ascension':10,'seed':seed}
            t=Trajectory(1,blob['version'],dict(spec));audit.begin(t)
            req={'op':'reset','mode':'run',**spec,'obs_format':29,'snapshots':True,'loop_cut':True,'stall_turns':20}
            a._proc.send(req);b._proc.send(req);oa=parse(a._proc.recv());ob=parse(b._proc.recv())
            for step in range(256):
                for field in ['header','tok_ints','tok_feats','tok_priv','cand_ints','cand_feats']:
                    assert np.array_equal(getattr(oa,field),getattr(ob,field),equal_nan=True),(seed,step,field)
                assert oa.extra==ob.extra
                if oa.done or oa.stuck:
                    assert not oa.stuck;audit.finish(t,oa,bool(oa.victory));games+=1;break
                rng=(random.getstate(),np.random.get_state(),torch.get_rng_state().clone())
                audit.observe(t,ob,potions_held)
                assert rng[0]==random.getstate() and np.array_equal(rng[1][1],np.random.get_state()[1])
                assert torch.equal(rng[2],torch.get_rng_state())
                la,_=net(collate_ragged(Ragged.from_obs([oa],np.array([1]))).to('cpu'))
                lb,_=net(collate_ragged(Ragged.from_obs([ob],np.array([1]))).to('cpu'))
                assert torch.equal(la,lb)
                action=int(la[0,:oa.num_actions].argmax())
                oa=a.step(action);ob=b.step(action);t.obs.append(ob);frames+=1;tokens+=len(ob.tok_ints)
    audit.close()
    assert frames>=256
    report.update(state='passed',ended_at=time.time(),native_identical_decisions=frames,completed_native_games=games,
       checks=['pool insertion/eviction/dedup','training-only provenance','50 identical native sampler selections',
               'stage transition/end/abort persistence','exact learner selected-index accounting',
               'paired native observations and frozen policy logits/actions','Python/NumPy/Torch RNG unchanged'],
       parent_sha256=sha(parent),instrumentation=read(ROOT/'patches/round5/manifest.json'),
       scope='Two native fixed-seed prefixes up to 256 decisions each; lifecycle/second-stage edge cases tested separately.')
    write_json(out/'audit.json',report);print(json.dumps(report),flush=True)

if __name__=='__main__':main()
