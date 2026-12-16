"""Audit the million-decision scratch run and paired independent evaluations."""
import hashlib
import json
from pathlib import Path
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from audit_smoke import ROOT, finite_tree, torch, ModelConfig, PolicyValueNet


def read(path):
    return json.loads(path.read_text())


def lines(path):
    return [json.loads(s) for s in path.read_text().splitlines()]


def evaluation(name, expected_version, checkpoint):
    folder = ROOT/'artifacts'/name
    meta = read(folder/'eval-manifest.json')
    assert meta['state'] == 'completed' and meta['runs'] == 64
    assert meta['training_run'] == str(ROOT/'runs/ironclad-start')
    assert meta['weights'] == 'raw' and meta['ascension'] == 10
    assert meta['checkpoint_sha256'] == hashlib.sha256(checkpoint.read_bytes()).hexdigest()
    rows = [r for f in folder.glob('runs_s*.jsonl') for r in lines(f)]
    assert len(rows) == len({r['seed'] for r in rows}) == 64
    assert all(r['asc'] == 10 and r['character'] == 'IRONCLAD' and r['version'] == expected_version for r in rows)
    assert not any(r['stuck'] for r in rows)
    assert len(list(folder.glob('A10/replays/*.jsonl.gz'))) == 64
    engine = (folder/'A10/engine.log').read_text()
    assert 'Exception' not in engine and 'ERROR' not in engine
    return rows, {'runs':64, 'wins':sum(r['win'] for r in rows), 'stuck':0,
                  'engine_stall_turns_rule_losses':sum(s.startswith('[stallcut]') for s in engine.splitlines()),
                  'mean_floor':statistics.mean(r['floor'] for r in rows),
                  'median_floor':statistics.median(r['floor'] for r in rows),
                  'max_floor':max(r['floor'] for r in rows),
                  'reached_act2':sum(r['act'] >= 1 for r in rows),
                  'reached_act3':sum(r['act'] >= 2 for r in rows)}


def window(rows):
    episodes = sum(r['run_episodes'] for r in rows)
    practice = [v for r in rows for k,v in r['cur'].items() if k not in ('run','mid')]
    n = sum(v[0] for v in practice)
    return {'updates':len(rows), 'run_episodes':episodes,
            'run_floor_mean_weighted':sum(r['run_floor_mean']*r['run_episodes'] for r in rows)/episodes,
            'practice_episodes':n,'practice_win_rate':sum(v[3] for v in practice)/n,
            'mean_value_loss':statistics.mean(r['loss_v'] for r in rows),
            'mean_entropy':statistics.mean(r['entropy'] for r in rows),
            'mean_kl':statistics.mean(r['approx_kl'] for r in rows)}


def main():
    torch.set_num_threads(4)
    run = ROOT/'runs/ironclad-start'
    session = read(run/'monitor-session.json')
    assert session['state'] == 'completed' and session['returncode'] == 0
    cfg = read(run/'config.json')
    history = lines(run/'config-history.jsonl')
    assert len(history) == 1 and not history[0]['resume'] and history[0]['total_steps'] == 0
    assert cfg['seed'] == 0 and cfg['actors']*cfg['envs_per_actor'] == 64
    assert cfg['total_steps'] == 1048576 and cfg['character'] == 'IRONCLAD'
    assert not cfg['distill_on'] and cfg['combat_anchor_coef'] == 0
    assert cfg['search_kl_coef'] == 0 and cfg['search_collect_rooms'] == ''
    console = (ROOT/'artifacts/train-start.console.log').read_text()
    assert '从检查点继续' not in console and 'Traceback' not in console
    engine_log = (run/'engine.log').read_text()
    assert 'Exception' not in engine_log and 'ERROR' not in engine_log
    stallcuts = sum(s.startswith('[stallcut]') for s in engine_log.splitlines())
    initial = torch.load(run/'initial.pt',map_location='cpu',weights_only=False)
    final = torch.load(run/'latest.pt',map_location='cpu',weights_only=False)
    assert final['total_steps'] >= cfg['total_steps']
    for key in ['state','opt','muon','fh_opt','fh_sd','ema']:
        assert key in final and finite_tree(final[key]), key
    torch.manual_seed(cfg['seed'])
    net = PolicyValueNet(ModelConfig(**cfg['model']))
    assert all(torch.equal(t,initial['state'][k]) for k,t in net.state_dict().items())
    changed = [n for n,p in net.named_parameters() if not torch.equal(p.detach(),final['state'][n])]
    assert any(n.startswith('cand_mlp.') for n in changed)
    assert any(n.startswith('cand_mlp_m.') for n in changed)
    rows = lines(run/'log.jsonl')
    assert [r['version'] for r in rows] == list(range(1,final['version']+1))
    assert rows[-1]['total_steps'] == final['total_steps']
    assert finite_tree(rows)
    for key in ['nan_skipped','stuck','stale_steps']:
        assert sum(r[key] for r in rows) == 0, key
    assert all(r['health']['grad_norm'] > 0 and 0 < r['macro_frac'] < 1 for r in rows)
    assert all(r['health']['upd']['cand_mlp'] > 0 and r['health']['upd']['cand_mlp_m'] > 0 for r in rows)
    full = sum(v[2] for r in rows for k,v in r['cur'].items() if k in ('run','mid'))
    practice = sum(v[2] for r in rows for k,v in r['cur'].items() if k not in ('run','mid'))
    assert full > 0 and practice > 0
    before,b_summary = evaluation('eval-start-v0',0,run/'initial.pt')
    after,a_summary = evaluation('eval-start-final',final['version'],run/'latest.pt')
    b = {r['seed']:r for r in before}; a = {r['seed']:r for r in after}
    assert b.keys() == a.keys()
    delta = [a[k]['floor']-b[k]['floor'] for k in b]
    resources = [r for r in lines(ROOT/'artifacts/monitor-resources.jsonl')
                 if session['started_at'] <= r['time'] <= session['ended_at']]
    cpu = [r['cpu_util'] for r in resources if r.get('cpu_util') is not None]
    report = {'status':'passed','updates':final['version'],'total_steps':final['total_steps'],
              'seed':0,'initialization':'fresh; initial checkpoint exactly matches seeded constructor',
              'changed_parameter_tensors':len(changed),'full_run_fresh_steps':full,
              'practice_fresh_steps':practice,'nan_skipped':0,'stuck':0,'stale_steps':0,
              'engine_stall_turns_rule_losses':stallcuts,
              'wall_seconds':session['ended_at']-session['started_at'],
              'resources':{'samples':len(resources),'scope':'whole machine, sampled every 10 seconds; includes baseline evaluation',
                           'mean_cpu_util':statistics.mean(cpu), 'max_cpu_util':max(cpu),
                           'max_ram_used_gib':max(r['ram_used_gib'] for r in resources),
                           'gpu_sampled_max_used_gib':{str(i):max(g['used_gib'] for r in resources for g in r['gpus'] if g['index']==i)
                                                       for i in range(4)}},
              'steady_effective_sps':(rows[-1]['total_steps']-rows[0]['total_steps'])/(rows[-1]['time']-rows[0]['time']),
              'median_collect_seconds':statistics.median(r['t_collect'] for r in rows[1:]),
              'median_learn_seconds':statistics.median(r['t_learn'] for r in rows[1:]),
              'max_policy_lag':max(r['lag'] for r in rows),
              'max_grad_norm':max(r['health']['grad_norm'] for r in rows),
              'mean_grad_clip_fraction':statistics.mean(r['health']['grad_clip_frac'] for r in rows),
              'first_5_updates':window(rows[:5]),'last_5_updates':window(rows[-5:]),
              'evaluation_before':b_summary,'evaluation_after':a_summary,
              'paired_floor_change':{'mean':statistics.mean(delta),'improved':sum(x>0 for x in delta),
                                     'unchanged':sum(x==0 for x in delta),'worse':sum(x<0 for x in delta)},
              'checkpoint_sha256':hashlib.sha256((run/'latest.pt').read_bytes()).hexdigest(),
              'scope':'initial learning diagnosis only; 64 validation seeds, no final A10 strength claim'}
    (ROOT/'artifacts/first-run-audit.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(report,ensure_ascii=False,indent=2))


if __name__=='__main__':main()
