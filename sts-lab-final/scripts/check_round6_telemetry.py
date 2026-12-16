"""Native frozen-action regression of the proposed telemetry, without installing it.

Executes the actual actor.receive function extracted from its enclosing loop;
replaces orchestration (restart/queue/log sampling), not reward or Boss bookkeeping.
Development replays are diagnostic-only and never exported to curriculum pools.
"""
import ast
import argparse
import copy
import gzip
import importlib.util
import json
import os
from pathlib import Path
import queue
import random
import sys
import time
from types import SimpleNamespace as NS

from lab import ROOT, RUNTIME, require_engine, engine_dll, write_json
from long_run import read, sha

OUT = ROOT / 'artifacts/round6-diagnosis/telemetry'


def load_module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    global OUT
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out',type=Path,default=OUT)
    OUT=parser.parse_args().out.resolve()
    settings = read(ROOT/'artifacts/local-runtime.json'); require_engine(settings)
    os.environ['STSLAB_DOTNET'] = settings['dotnet']
    os.environ['STS2_GAME_DIR'] = settings['game_dir']
    sys.path.insert(0, str(RUNTIME/'python'))
    import numpy as np
    import torch
    from sts2env import Sts2Env
    from sts2env.protocol import parse, DecisionKind
    from sts2rl import actor
    from sts2rl.config import TrainConfig
    from sts2rl.curriculum import SnapshotPools
    from sts2rl.features import Ragged, collate_ragged
    from sts2rl.model import ModelConfig, PolicyValueNet, load_state
    from sts2rl.train import gae, gae_macro, fight_cuts, hl_target

    torch.set_num_threads(2)
    OUT.mkdir(parents=True, exist_ok=False)
    old = load_module(ROOT/'patches/round5/curriculum_audit.py', 'old_audit')
    new_path = ROOT/'patches/round6/curriculum_audit.py'
    new = load_module(new_path, 'new_audit')
    # Keep snapshot handling out of the diagnostic experiment. No evaluation
    # origin is relabeled as a training source or written to a training archive.
    class DiagnosticAudit(new.CurriculumAudit):
        def pool_added(self, *args, **kwargs):
            pass
    src = (RUNTIME/'python/sts2rl/actor.py').read_text()
    loop = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == '_actor_loop')
    receive = next(n for n in loop.body if isinstance(n, ast.FunctionDef) and n.name == 'receive')
    code = compile(ast.Module(body=[receive], type_ignores=[]), str(RUNTIME/'python/sts2rl/actor.py'), 'exec')
    parent = Path(read(ROOT/'configs/ironclad-round6-plan.json')['parent']['checkpoint'])
    blob = torch.load(parent, map_location='cpu', weights_only=False)
    cfg = TrainConfig(**{**blob['config'], 'model':ModelConfig(**blob['config']['model'])})
    net = PolicyValueNet(cfg.model).eval(); load_state(net, blob['state'])
    vocab = (RUNTIME/'engine/catalog/vocab.txt').read_text().splitlines()
    folder = parent.parent
    rows = [json.loads(s) for f in sorted(folder.glob('runs_s*.jsonl')) for s in f.read_text().splitlines() if s.strip()]
    def bosses(r): return [c for c in r['combats'] if c['act']==2 and c['room']=='Boss']
    predicates = [('victory', lambda r:r['win']), ('second_defeat', lambda r:not r['win'] and len(bosses(r))==2),
                  ('first_defeat', lambda r:not r['win'] and len(bosses(r))==1),
                  ('early_defeat', lambda r:not r['win'] and not bosses(r))]
    cases = [(name, next(r for r in rows if pred(r))) for name,pred in predicates]
    report = {'state':'running', 'started_at':time.time(), 'engine_sha256':sha(engine_dll()),
              'parent_sha256':sha(parent), 'patch_sha256':sha(new_path), 'actor_sha256':sha(RUNTIME/'python/sts2rl/actor.py'),
              'checker_sha256':sha(Path(__file__)),
              'scope':'Frozen native action replays; no policy training, no win-rate estimate', 'cases':[]}
    write_json(OUT/'audit.json', report)

    def context(t, audit, config):
        q = queue.Queue(); env = dict(vars(actor)); finished=[]
        def end(t, o):
            actor._finish(config, t, o, q, 0)
            if audit: audit.finish(t, o, bool(o.victory) and not o.stuck)
            finished.append(o)
        env.update(cfg=config, trajs=[t], audit=audit, srch=None, pools=SnapshotPools(config.snapshot_pool),
                   vocab=vocab, room_log=NS(sample=lambda:False), act_pools={}, rng=np.random.default_rng(93),
                   solver=NS(maybe_export=lambda *args:None), end=end, start=lambda i:None,
                   ready_obs={}, log_stuck=lambda *a: (_ for _ in ()).throw(AssertionError(str(a))))
        exec(code, env)
        return env, q, finished

    with (OUT/'engine.log').open('w') as log, Sts2Env(log=log) as a, Sts2Env(log=log) as b, torch.inference_mode():
        for name, row in cases:
            dest=OUT/name;dest.mkdir(); audit=DiagnosticAudit(dest,0)
            legacy=old.CurriculumAudit(dest,1)
            ts=[actor.Trajectory(1,blob['version'],{'seed':row['seed']}) for _ in range(3)]
            audit.begin(ts[1]);legacy.begin(ts[2])
            contexts=[context(ts[0],None,cfg),context(ts[1],audit,cfg)]
            replay=folder/'A10/replays'/f"v{row['version']}_{row['seed']}.jsonl.gz"
            with gzip.open(replay,'rt') as f:
                header=json.loads(next(f));frames=[json.loads(s) for s in f if s.strip()]
            req={'op':'reset','mode':'run','character':'IRONCLAD','ascension':10,'seed':row['seed'],
                 'obs_format':29,'snapshots':True,'route_summary':True,'future_content':True,'loop_cut':True,'stall_turns':20}
            a._proc.send(req);b._proc.send(req)
            raw_a=a._proc.recv();raw_b=b._proc.recv();parity=0;stage_headers=[]
            for i in range(len(frames)+1):
                oa,ob=parse(raw_a),parse(raw_b)
                for field in ['header','tok_ints','tok_feats','tok_priv','cand_ints','cand_feats']:
                    assert np.array_equal(getattr(oa,field),getattr(ob,field),equal_nan=True),(name,i,field)
                assert oa.extra==ob.extra
                if not oa.done:
                    before_batch=collate_ragged(Ragged.from_obs([oa],np.array([1]))).to('cpu')
                    before_logits,before_value=net(before_batch)
                rng_before=(random.getstate(),np.random.get_state(),torch.get_rng_state().clone())
                legacy.observe(ts[2],ob,actor.potions_held)
                for ctx,_,_ in contexts:ctx['receive'](0,oa)
                assert random.getstate()==rng_before[0]
                state=np.random.get_state();assert state[0]==rng_before[1][0] and np.array_equal(state[1],rng_before[1][1]) and state[2:]==rng_before[1][2:]
                assert torch.equal(torch.get_rng_state(),rng_before[2])
                assert contexts[0][0]['rng'].bit_generator.state==contexts[1][0]['rng'].bit_generator.state
                # Duplicate observations must not duplicate entry records. This
                # calls telemetry only; replaying actor.receive itself twice is invalid.
                audit.observe(ts[1],ob,actor.potions_held)
                if ob.extra and 'combat' in ob.extra and ob.extra['combat']['act']==2 and ob.extra['combat']['room']=='Boss':
                    stage_headers.append({'stage_header':int(ob.header[23]),'prior_bosses':copy.deepcopy(ts[0].bosses),
                                          'hp':int(ob.hp),'floor':int(ob.floor)})
                assert ts[0].rewards==ts[1].rewards and ts[0].bosses==ts[1].bosses
                if oa.done:
                    assert i==len(frames) and bool(oa.victory)==bool(row['win']) and not oa.stuck
                    legacy.finish(ts[2],ob,bool(ob.victory));break
                assert i<len(frames) and int(oa.decision)==frames[i]['d']
                action=frames[i]['a'];assert 0<=action<oa.num_actions
                # Actual frozen model predictions, paired before/after telemetry.
                batch=collate_ragged(Ragged.from_obs([oa],np.array([1]))).to('cpu')
                logits,value=net(batch); logits2,value2=net(batch)
                assert torch.equal(logits,logits2) and torch.equal(value,value2)
                assert torch.equal(before_logits,logits) and torch.equal(before_value,value)
                parity+=1
                for t,(_,q,_) in zip(ts[:2],contexts):
                    if cfg.run_segment_steps and oa.decision==DecisionKind.MAP and len(t.obs)-t.seg0>=cfg.run_segment_steps:
                        actor.send_segment(t,float(value[0]),q,0,oa)
                    t.obs.append(oa);t.actions.append(action);t.rewards.append(0.)
                    t.values.append(float(value[0]));t.logp.append(float(logits.log_softmax(-1)[0,action]));t.logp_mu.append(t.logp[-1])
                    t.vers.append(blob['version']);t.phi.append(float('nan'));t.forced.append(False)
                    t.anc.append(False);t.det.append(False);t.sig.append(0)
                ts[2].obs.append(ob)
                a._proc.send({'op':'step','action':action});b._proc.send({'op':'step','action':action})
                raw_a=a._proc.recv();raw_b=b._proc.recv()
            got=ts[1].audit['stages'];expected=['first','second'] if len(bosses(row))==2 else ['first'] if bosses(row) else []
            assert list(got)==expected,(name,got,expected)
            for stage, combat in zip(expected,bosses(row)):
                assert got[stage]['hp']==combat['hp'] and got[stage]['potions']==combat['potions']
            assert len(contexts[0][2])==len(contexts[1][2])==1
            segments=[item[2] for item in list(contexts[1][1].queue)]
            assert sum(s['len'] for s in segments)==len(frames)
            signal=[]
            for s in segments:
                cuts=fight_cuts(s['ragged'].header,at_map=cfg.combat_fight_boot_map)
                adv,ret=gae(s['values'],s['rewards'],cfg.gamma,cfg.lam,cuts,s['boot'])
                gae_macro(s['values'],s['rewards'],s['macro'],cfg.macro_lam,adv,ret,s['forced'],s['boot'])
                assert np.isfinite(adv).all() and np.isfinite(ret).all()
                signal.append({'length':s['len'],'segment':bool(s.get('segment')),'boot':s['boot'],
                               'fight_cuts':int(cuts.sum()),'macro_steps':int(s['macro'].sum()),
                               'reward_sum':float(s['rewards'].sum()),'return_min':float(ret.min()),'return_max':float(ret.max()),
                               'above_hl_max':int((ret>cfg.model.hl_max).sum())})
            audit.close();legacy.close()
            record={'name':name,'seed':row['seed'],'steps':parity,'win':bool(row['win']),
                    'terminal_hp':int(oa.hp),'old_stages':list(ts[2].audit['stages']),'new_stages':got,
                    'native_stage_headers':stage_headers,'reward_sum_receive_and_finish':sum(ts[1].rewards),
                    'last_reward':ts[1].rewards[-1],'segments':signal,'replay_sha256':sha(replay)}
            report['cases'].append(record);write_json(OUT/'audit.json',report)
            print(json.dumps({'case':name,'steps':parity,'stages':list(got)}),flush=True)

    # Synthetic protocol edges supplement (do not masquerade as) native coverage.
    edge=OUT/'edges';edge.mkdir();audit=new.CurriculumAudit(edge,0)
    for mode,spec,history in [(1,{},[['2:FIRST',True]]),(0,{'next_encounter':'SECOND'},[])]:
        t=actor.Trajectory(mode,2281,{'seed':'DIAGNOSTIC_EDGE',**spec});t.bosses=history;audit.begin(t)
        hd=np.zeros(24,dtype=int);hd[23]=int(mode==0)
        o=NS(done=True,stuck=False,num_actions=0,header=hd,hp=0,max_hp=0,floor=50,
             extra={'combat':{'act':2,'room':'Boss','encounter':'SECOND'}} if mode else None)
        audit.observe(t,o,lambda o:(_ for _ in ()).throw(AssertionError('terminal potion read')))
        audit.observe(t,o,lambda o:0)
        assert t.audit['stages']['second']['hp'] is None
        audit.finish(t,o,False)
    audit.close();assert sum(audit.stage_unobserved.values())==2 and not audit.stage_counts
    edges=torch.linspace(cfg.model.hl_min,cfg.model.hl_max,cfg.model.hl_bins+1)
    clipped=hl_target(torch.tensor([8.,9.,10.]),edges,cfg.hl_sigma)
    assert torch.equal(clipped[0],clipped[1]) and torch.equal(clipped[1],clipped[2])
    report.update(state='passed',ended_at=time.time(),edge_cases='terminal/no-decision entry is unknown, deduplicated; never treated as HP=0 entry',
                  hl_target_clips_above=cfg.model.hl_max,hl_scalar_full=cfg.hl_scalar_full,
                  limitations=['Development replays selected to cover outcomes, not estimate win rate.',
                    'Native actor.receive, _finish and send_segment executed; action-time discard/exploration bookkeeping is not replayed.',
                    'GAE diagnostics are before batch fight-end centering; no PPO update performed.',
                    'Terminal/no-decision entry edges are synthetic protocol tests, not claimed native occurrences.',
                    'The old sampler and runtime files are unchanged; patch not installed by this script.'])
    write_json(OUT/'audit.json',report)
    print(json.dumps({'state':report['state'],'cases':len(report['cases']),'out':str(OUT)}),flush=True)


if __name__=='__main__':main()
