"""Read actual logs/processes/checkpoints for a long run; --final audits completion."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import statistics
import time

from lab import ROOT, write_json, engine_dll
from long_run import read, sha, checkpoint_info, evaluate_result, paired_outcomes


def alive(pid, token):
    try:
        stat = Path(f'/proc/{pid}/stat').read_text().split()
        cmd = Path(f'/proc/{pid}/cmdline').read_bytes().replace(b'\0', b' ')
        return stat[2] != 'Z' and token.encode() in cmd
    except OSError:
        return False


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--name', default='a10-round2')
    ap.add_argument('--final', action='store_true')
    args = ap.parse_args()
    out = ROOT / 'artifacts' / args.name
    state = read(out / 'status.json')
    report = {'time': time.time(), 'experiment': args.name, 'driver_state': state['state'],
              'driver_alive': alive(state.get('driver_pid', 0), f'run --name {args.name}'),
              'elapsed_hours': (time.time() - state['started_at']) / 3600,
              'training_remaining_hours': max(0, state['training_deadline'] - time.time()) / 3600,
              'arms': [], 'evaluations': [], 'paired_evaluations': [], 'errors': []}
    engines = Counter()
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit():
            continue
        try:
            if b'Sts2Headless.dll' in (proc / 'cmdline').read_bytes():
                engines[os.readlink(proc / 'fd/2')] += 1
        except OSError:
            pass
    for arm in state['arms']:
        run = Path(arm['run'])
        rows = [json.loads(line) for line in (run / 'log.jsonl').read_text().splitlines()]
        session = read(run / 'monitor-session.json')
        live = alive(session.get('pid', 0), str(run / 'launch-config.json'))
        assert rows, f"{arm['name']}: no actual update"
        versions = [r['version'] for r in rows]
        contiguous = versions == list(range(arm['parent']['version'] + 1, versions[-1] + 1))
        cur, bosses = {}, {}
        for r in rows:
            for k, values in r.get('cur', {}).items():
                if k not in cur:
                    cur[k] = [0] * len(values)
                cur[k] = [a+b for a,b in zip(cur[k], values)]
            for k, values in r.get('run_bosses', {}).items():
                old = bosses.setdefault(k, [0, 0])
                old[0] += values[0]
                old[1] += values[1]
        errors = []
        if not contiguous:
            errors.append('noncontiguous update versions')
        if any(r['nan_skipped'] for r in rows):
            errors.append('nonfinite gradient updates skipped')
        if state.get('post_final_confirmation') and any(r['stuck'] for r in rows):
            errors.append('stuck episode requires review')
        config=read(arm['config'])
        if state.get('post_final_confirmation') and any(
            r.get('lr_now') != round(config['lr'],4) or r.get('muon_lr') != round(config['muon_lr'],4)
            for r in rows):
            errors.append('logged learning rate differs from configured rate')
        first = rows[0]
        steady = rows[1:]
        entry = {'name': arm['name'], 'state': arm['state'], 'learner_alive': live,
                 'learner_pid': session.get('pid'), 'engine_processes': engines[str(run / 'engine.log')],
                 'updates': len(rows), 'version': rows[-1]['version'],
                 'total_steps': rows[-1]['total_steps'], 'added_steps': rows[-1]['total_steps'] - arm['parent']['total_steps'],
                 'last_update_age_seconds': time.time() - rows[-1]['time'],
                 'steady_effective_sps': ((rows[-1]['total_steps'] - first['total_steps']) /
                       (rows[-1]['time'] - first['time'])) if steady else None,
                 'median_collect_seconds': statistics.median(r['t_collect'] for r in rows),
                 'median_learn_seconds': statistics.median(r['t_learn'] for r in rows),
                 'stale_steps': sum(r['stale_steps'] for r in rows),
                 'nan_skipped': sum(r['nan_skipped'] for r in rows),
                 'stuck': sum(r['stuck'] for r in rows),
                 'training_full_runs': sum(r['run_episodes'] for r in rows),
                 'training_boss_wins_encounters': bosses, 'curriculum_totals_raw': cur,
                 'errors': errors}
        if args.final:
            if live or entry['engine_processes']:
                errors.append('training processes still alive')
            if arm['state'] != 'trained' or session.get('returncode') != 0:
                errors.append('training not normally finished')
            info = checkpoint_info(run / 'latest.pt', verify=True)
            entry['checkpoint'] = {k: v for k, v in info.items() if k != 'config'}
            if (info['version'], info['total_steps']) != (rows[-1]['version'], rows[-1]['total_steps']):
                errors.append('checkpoint/log mismatch')
            provenance = read(run / 'branch-provenance.json')
            if sha(provenance['parent_checkpoint']) != arm['parent']['sha256']:
                errors.append('parent checkpoint changed')
            stop = read(run / 'training-stop.json')
            entry['stop'] = stop
            if info['total_steps'] < state['max_cumulative_steps']:
                if state.get('require_full_step_budget'):
                    errors.append('required added decision budget not reached')
                if stop.get('reason') != 'deadline' or not stop.get('at_update_boundary') or stop.get('time', 0) < state['training_deadline']:
                    errors.append('authorized time budget not completed at update boundary')
            import torch
            old = torch.load(provenance['parent_checkpoint'], map_location='cpu', weights_only=False)
            new = torch.load(run / 'latest.pt', map_location='cpu', weights_only=False)
            if state.get('post_final_confirmation'):
                if (any(g['lr'] != config['lr'] for g in new['opt']['param_groups']) or
                    new['muon']['lr'] != config['muon_lr'] or
                    any(g['lr'] != config['fh_lr'] for g in new['fh_opt']['param_groups'])):
                    errors.append('saved optimizer learning rate mismatch')
            for opt in ('opt', 'fh_opt'):
                deltas = [int(new[opt]['state'][k]['step']) - int(v['step'])
                          for k,v in old[opt]['state'].items() if 'step' in v]
                if min(deltas) < 0 or max(deltas) <= 0:
                    errors.append(f'{opt} counters did not advance continuously')
            entry['parameter_tensors_changed'] = sum(not torch.equal(v, old['state'][k]) for k,v in new['state'].items())
            if entry['parameter_tensors_changed'] < 100:
                errors.append('insufficient evidence of parameter updates')
            del old, new
        report['arms'].append(entry)
        report['errors'].extend(f"{arm['name']}: {e}" for e in errors)
    seeds = {}
    for job in state['evaluations']:
        item = {k: job[k] for k in ('arm', 'phase', 'state', 'version', 'total_steps', 'runs')}
        if job['state'] == 'completed':
            item['result'] = evaluate_result(job)
            data = [json.loads(line) for p in Path(job['out']).glob('runs_s*.jsonl') for line in p.read_text().splitlines()]
            actual = {r['seed']: bool(r['win']) for r in data}
            expected = {f"{job['seed_prefix']}{i:04d}" for i in range(job['runs'])}
            if set(actual) != expected:
                report['errors'].append(f"{job['arm']}/{job['phase']}: unexpected seed set")
            seeds[(job['phase'], job['arm'])] = actual
        elif args.final:
            report['errors'].append(f"{job['arm']}/{job['phase']}: evaluation {job['state']}")
        report['evaluations'].append(item)
    arm_names = [arm['name'] for arm in state['arms']]
    for phase in dict.fromkeys(j['phase'] for j in state['evaluations']):
        a, b = seeds.get((phase, arm_names[0])), seeds.get((phase, arm_names[1]))
        if a is not None and b is not None:
            if set(a) != set(b):
                report['errors'].append(f'{phase}: pair seed sets differ')
            else:
                report['paired_evaluations'].append({'phase': phase, 'runs': len(a),
                    f'{arm_names[0]}_only_wins': sum(a[s] and not b[s] for s in a),
                    f'{arm_names[1]}_only_wins': sum(b[s] and not a[s] for s in a),
                    'both_win': sum(a[s] and b[s] for s in a)})
    if args.final:
        if report['driver_alive'] or state['state'] != 'completed':
            report['errors'].append('driver still active or not completed')
        if {j['arm'] for j in state['evaluations'] if j['phase'] == 'final' and j['state'] == 'completed'} != set(arm_names):
            report['errors'].append('missing final evaluation pair')
        if state.get('post_final_confirmation'):
            confirmation=state['final_confirmation']
            report['final_confirmation']=confirmation
            if sha(engine_dll()) != state['engine_sha256']:
                report['errors'].append('engine changed during experiment')
            if confirmation['state']=='completed':
                candidate=seeds.get(('confirmation',confirmation['selected_arm']))
                parent=seeds.get(('confirmation','parent'))
                if candidate is None or parent is None:
                    report['errors'].append('missing candidate/parent confirmation pair')
                elif paired_outcomes(candidate,parent) != confirmation['paired']:
                    report['errors'].append('confirmation paired result mismatch')
            elif confirmation['state']=='skipped_zero_final_wins':
                if any(j.get('result',{}).get('wins') for j in state['evaluations'] if j['phase']=='final'):
                    report['errors'].append('confirmation was skipped despite a final win')
            else:
                report['errors'].append('post-final confirmation incomplete')
    report['audit'] = 'failed' if report['errors'] else ('passed' if args.final else 'progress_only')
    write_json(out / ('final-audit.json' if args.final else 'progress-audit.json'), report)
    brief = {**report, 'arms': [{k: v for k,v in a.items() if k not in ('training_boss_wins_encounters', 'curriculum_totals_raw')}
                               for a in report['arms']]}
    print(json.dumps(brief, ensure_ascii=False, indent=2))
    return 2 if report['errors'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
