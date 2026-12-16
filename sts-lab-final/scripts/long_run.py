"""Bounded, tmux-friendly two-arm continuation with serial independent evaluation.

Training stays in the existing single-learner PPO implementation. This driver
only owns budgets, frozen checkpoints, evaluation scheduling and provenance.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import signal
import statistics
import subprocess
import sys
import time

from lab import ROOT, RUNTIME, require_engine, write_json, engine_dll
from monitor import read_lines


def read(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {}


def sha(path):
    with Path(path).open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def checkpoint_info(path, verify=False):
    import torch
    torch.set_num_threads(4)
    blob = torch.load(path, map_location='cpu', weights_only=False)
    required = ['state', 'opt', 'muon', 'ema', 'fh_opt', 'fh_sd']
    if not all(k in blob for k in required):
        raise ValueError(f'Missing resumable state in {path}')
    def finite(v):
        if torch.is_tensor(v):
            return bool(torch.isfinite(v).all())
        if isinstance(v, dict):
            return all(finite(x) for x in v.values())
        if isinstance(v, (list, tuple)):
            return all(finite(x) for x in v)
        return not isinstance(v, float) or math.isfinite(v)
    if verify and not all(finite(blob[k]) for k in required):
        raise ValueError(f'Nonfinite checkpoint: {path}')
    counters = {}
    for key in ('opt', 'fh_opt'):
        steps = [int(s['step']) for s in blob[key]['state'].values() if 'step' in s]
        counters[key] = {'count': len(steps), 'min': min(steps), 'max': max(steps)}
    return {'version': blob['version'], 'total_steps': blob['total_steps'],
            'optimizer_steps': counters, 'sha256': sha(path),
            'finite_checked': verify, 'config': blob['config']}


def prepare(a):
    if not re.fullmatch(r'[a-z0-9_-]+', a.name):
        raise ValueError('Invalid experiment name')
    if a.train_hours <= 0 or a.eval_hours <= 0 or a.final_runs <= 0:
        raise ValueError('Budgets and final run count must be positive')
    parent_plan = read(Path(a.parent_plan))
    names = [p['name'] for p in parent_plan['arms']]
    if len(names) != 2 or len(set(names)) != 2 or any(not re.fullmatch(r'[a-z0-9_-]+', n) for n in names):
        raise ValueError('Exactly two distinctly named arms are required')
    out = ROOT / 'artifacts' / a.name
    targets = [ROOT / 'runs' / f'{a.name}-{name}' for name in names]
    if out.exists() or any(p.exists() for p in targets):
        raise ValueError('Experiment exists; inspect its processes/state, do not overwrite')
    settings = read(ROOT / 'artifacts/local-runtime.json')
    require_engine(settings)
    parents = []
    for arm in parent_plan['arms']:
        ckpt = Path(arm['parent_checkpoint'])
        info = checkpoint_info(ckpt, verify=True)
        if (info['sha256'] != arm['parent_sha256'] or info['version'] != arm['parent_version']
                or info['total_steps'] != arm['parent_steps']):
            raise ValueError(f'Parent identity mismatch: {ckpt}')
        if set(arm.get('overrides', {})) - set(info['config']):
            raise ValueError('Unknown training override')
        parents.append((arm, info))
    if parent_plan.get('require_shared_parent') and len({i['sha256'] for _, i in parents}) != 1:
        raise ValueError('Paired experiment requires identical parent checkpoints')
    protocol = parent_plan.get('post_final_confirmation')
    if protocol and (a.confirm_runs != 0 or not parent_plan.get('require_shared_parent')):
        raise ValueError('Final candidate/parent confirmation requires shared parent and auto-confirm disabled')
    if protocol and (protocol.get('runs', 0) <= 0 or protocol.get('tie_break_arm') not in names):
        raise ValueError('Invalid final confirmation sample count or tie-break arm')
    out.mkdir(parents=True)
    arms = []
    for device, (parent, info) in enumerate(parents):
        name = parent['name']
        run = ROOT / 'runs' / f'{a.name}-{name}'
        run.mkdir()
        shutil.copyfile(parent['parent_checkpoint'], run / 'latest.pt')
        if sha(run / 'latest.pt') != info['sha256']:
            raise ValueError('Parent copy mismatch')
        cfg = {**info['config'], **parent.get('overrides', {}), 'run_dir': str(run), 'actors': 2, 'envs_per_actor': 16,
               'learner_device': f'cuda:{device}', 'actor_device': f'cuda:{device}',
               'seed': parent_plan.get('training_seed', 202), 'total_steps': a.max_steps, 'save_every': 8}
        if cfg['total_steps'] <= info['total_steps']:
            raise ValueError('Step cap must exceed parent steps')
        config = ROOT / 'configs/experiments' / f'{a.name}-{name}.json'
        write_json(config, cfg)
        write_json(run / 'launch-config.json', info['config'])
        write_json(run / 'status.json', {k: info[k] for k in ('version', 'total_steps')})
        provenance = {**parent, 'parent_optimizer_steps': info['optimizer_steps'],
                      'seed': cfg['seed'], 'live_environments_and_snapshot_pools_restored': False,
                      'changes': {k: [info['config'].get(k), v] for k, v in cfg.items()
                                  if info['config'].get(k) != v}}
        write_json(run / 'branch-provenance.json', provenance)
        arms.append({'name': name, 'run': str(run), 'config': str(config),
                     'parent': {k: info[k] for k in ('version', 'total_steps', 'optimizer_steps', 'sha256')},
                     'state': 'prepared', 'milestones': {}})
    plan = {'name': a.name, 'state': 'prepared', 'created_at': time.time(), 'arms': arms,
            'train_seconds': a.train_hours * 3600, 'eval_reserve_seconds': a.eval_hours * 3600,
            'max_cumulative_steps': a.max_steps, 'milestone_steps': a.milestones,
            'milestone_runs': a.milestone_runs, 'final_runs': a.final_runs,
            'confirmation_runs': a.confirm_runs, 'validation_prefix': parent_plan.get('validation_prefix', 'STSLAB_R1_VALID_'),
            'confirmation_prefix': parent_plan.get('confirmation_prefix', 'STSLAB_R2_CONFIRM_'), 'evaluation_device': 'cuda:2',
            'milestone_runs_by_steps': parent_plan.get('milestone_runs_by_steps', {}),
            'parent_plan': str(Path(a.parent_plan).resolve()),
            'training_note': parent_plan.get('training_note', '第二轮：7小时预算；沿用第一轮课程；单GPU学习；到完整更新边界保存退出'),
            'primary_metric': 'independent A10 full-run win rate',
            'budget_change': parent_plan.get('budget_description', 'User authorized 7-8 hours: 20M is a checkpoint, not the old stop cap.'),
            'trainer_sha256': sha(RUNTIME / 'python/sts2rl/train.py'),
            'driver_sha256': sha(Path(__file__)), 'evaluations': [], 'events': []}
    plan['engine_sha256'] = sha(engine_dll())
    plan['require_full_step_budget'] = parent_plan.get('require_full_step_budget', False)
    if protocol:
        parent_copy = out/'confirmation-parent.pt'
        shutil.copyfile(parents[0][0]['parent_checkpoint'], parent_copy)
        assert sha(parent_copy) == parents[0][1]['sha256']
        plan['post_final_confirmation'] = protocol
        plan['confirmation_parent_checkpoint'] = str(parent_copy)
        plan['final_confirmation'] = {'state':'waiting_for_final_pair'}
    write_json(out / 'plan.json', plan)
    write_json(out / 'status.json', plan)
    print(json.dumps({'prepared': a.name, 'arms': [a['run'] for a in arms],
                      'train_hours': a.train_hours, 'evaluation_reserve_hours': a.eval_hours}, ensure_ascii=False), flush=True)


def freeze(arm, phase, minimum=0):
    run = Path(arm['run'])
    dest = run / f'snapshot-{phase}.pt'
    if dest.exists():
        raise ValueError(f'Refuse to overwrite frozen checkpoint: {dest}')
    # Open the source inode before copying: the learner only replaces latest.pt atomically.
    tmp = dest.with_suffix('.tmp')
    with (run / 'latest.pt').open('rb') as src, tmp.open('wb') as dst:
        shutil.copyfileobj(src, dst)
    info = checkpoint_info(tmp)
    if info['total_steps'] < minimum:
        tmp.unlink()
        return None
    tmp.replace(dest)
    return {'checkpoint': str(dest), **{k: info[k] for k in ('version', 'total_steps', 'sha256')}}


def launch(args, log, env=None):
    with Path(log).open('w') as f:
        return subprocess.Popen(args, cwd=ROOT, env=env, stdout=f, stderr=subprocess.STDOUT,
                                start_new_session=True)


def evaluate_result(job):
    folder = Path(job['out'])
    manifest = read(folder / 'eval-manifest.json')
    if manifest.get('state') != 'completed' or manifest.get('checkpoint_sha256') != job['sha256']:
        raise ValueError('Evaluation manifest/checkpoint mismatch')
    if job.get('engine_sha256') and manifest.get('engine_sha256') != job['engine_sha256']:
        raise ValueError('Evaluation engine identity mismatch')
    rows = [json.loads(line) for p in folder.glob('runs_s*.jsonl') for line in p.read_text().splitlines()]
    n = job['runs']
    if len(rows) != n or len({r['seed'] for r in rows}) != n:
        raise ValueError('Incomplete or duplicated evaluation seeds')
    if any(r['asc'] != 10 or r['character'] != 'IRONCLAD' or r['version'] != job['version']
           or not r['seed'].startswith(job['seed_prefix']) or r.get('stuck') for r in rows):
        raise ValueError('Invalid evaluation settings or stuck episode')
    wins = sum(r['win'] for r in rows)
    p = wins / n
    z = 1.96
    mid = (p + z*z/(2*n)) / (1 + z*z/n)
    half = z * math.sqrt(p*(1-p)/n + z*z/(4*n*n)) / (1 + z*z/n)
    result = {'runs': n, 'wins': wins, 'win_rate': p, 'wilson_95': [max(0, mid-half), min(1, mid+half)],
              'mean_floor': statistics.mean(r['floor'] for r in rows),
              'reach_act2': sum(r['act'] >= 1 or r['win'] for r in rows),
              'reach_act3': sum(r['act'] >= 2 or r['win'] for r in rows),
              'version': job['version'], 'total_steps': job['total_steps'],
              'checkpoint_sha256': job['sha256']}
    write_json(folder / 'summary.json', result)
    return result


def enqueue(state, arm, phase, snap, runs, prefix, priority=1):
    job = {**snap, 'arm': arm['name'], 'phase': phase, 'runs': runs,
           'seed_prefix': prefix, 'priority': priority, 'state': 'queued',
           'out': str(ROOT / 'artifacts' / f"eval-{state['name']}-{arm['name']}-{phase}")}
    if state.get('engine_sha256'):
        job['engine_sha256'] = state['engine_sha256']
    state['evaluations'].append(job)
    return job


def paired_outcomes(candidate, parent):
    """Exact two-sided paired binomial/McNemar test on discordant victories."""
    if candidate.keys() != parent.keys():
        raise ValueError('Confirmation seed sets differ')
    cw = sum(candidate[s] and not parent[s] for s in candidate)
    pw = sum(parent[s] and not candidate[s] for s in candidate)
    n = cw + pw
    p = min(1.0, 2 * sum(math.comb(n,k) for k in range(min(cw,pw)+1)) / 2**n) if n else 1.0
    return {'runs':len(candidate),'candidate_only_wins':cw,'parent_only_wins':pw,
            'both_win':sum(candidate[s] and parent[s] for s in candidate),
            'win_rate_difference':(cw-pw)/len(candidate),'exact_two_sided_p':p}


def maybe_final_confirm(state):
    protocol = state.get('post_final_confirmation')
    if not protocol:
        return
    status = state['final_confirmation']
    if status['state'] == 'waiting_for_final_pair':
        finals = [j for j in state['evaluations'] if j['phase']=='final' and j['state']=='completed']
        names = {a['name'] for a in state['arms']}
        if {j['arm'] for j in finals} != names or len(finals)!=len(names):
            return
        if any(a['state']!='trained' or a['final_checkpoint']['total_steps']<state['max_cumulative_steps']
               or 'stop_requested_reason' in a for a in state['arms']):
            status.update(state='skipped_incomplete_training',reason='Do not promote an interrupted or short-budget arm')
            return
        if not any(j['result']['wins'] for j in finals):
            status.update(state='skipped_zero_final_wins',reason='Both final validation arms had zero full-run victories')
            return
        winner = sorted(finals,key=lambda j:(-j['result']['wins'],j['arm']!=protocol['tie_break_arm']))[0]
        arm = next(a for a in state['arms'] if a['name']==winner['arm'])
        snap = {k:winner[k] for k in ('checkpoint','version','total_steps','sha256')}
        enqueue(state,arm,'confirmation',snap,protocol['runs'],state['confirmation_prefix'],priority=-2)
        parent = state['arms'][0]['parent']
        psnap = {k:parent[k] for k in ('version','total_steps','sha256')}
        psnap['checkpoint'] = state['confirmation_parent_checkpoint']
        enqueue(state,{'name':'parent'},'confirmation',psnap,protocol['runs'],state['confirmation_prefix'],priority=-2)
        status.update(state='scheduled',selected_arm=winner['arm'],selected_sha256=winner['sha256'],
                      parent_sha256=parent['sha256'],selected_at=time.time())
    if status['state']=='scheduled':
        jobs = [j for j in state['evaluations'] if j['phase']=='confirmation']
        if len(jobs)!=2 or not all(j['state']=='completed' for j in jobs):
            return
        outcomes={}
        for job in jobs:
            rows = [json.loads(line) for f in Path(job['out']).glob('runs_s*.jsonl') for line in f.read_text().splitlines()]
            data = {r['seed']:bool(r['win']) for r in rows}
            expected = {f"{job['seed_prefix']}{i:04d}" for i in range(job['runs'])}
            if len(rows)!=len(data) or set(data)!=expected:
                raise ValueError('Invalid final confirmation seed membership')
            outcomes[job['arm']]=data
        status.update(state='completed',paired=paired_outcomes(outcomes[status['selected_arm']],outcomes['parent']))
def maybe_confirm(state):
    if state.get('confirmation_scheduled') or not state['confirmation_runs']:
        return
    for phase in dict.fromkeys(j['phase'] for j in state['evaluations']):
        pair = [j for j in state['evaluations'] if j['phase'] == phase and j['state'] == 'completed']
        if len(pair) != 2 or not any(j['result']['wins'] for j in pair):
            continue
        for job in pair:
            arm = next(a for a in state['arms'] if a['name'] == job['arm'])
            snap = {k: job[k] for k in ('checkpoint', 'version', 'total_steps', 'sha256')}
            enqueue(state, arm, 'confirmation', snap, state['confirmation_runs'],
                    state['confirmation_prefix'], priority=0)
        state['confirmation_scheduled'] = {'phase': phase, 'time': time.time()}
        break


def request_stop(arm, reason):
    (Path(arm['run']) / 'STOP_REQUEST').write_text(reason + '\n')
    arm.setdefault('stop_requested_at', time.time())
    arm['stop_requested_reason'] = reason


def run(name):
    out = ROOT / 'artifacts' / name
    state = read(out / 'status.json')
    if state.get('state') != 'prepared':
        raise ValueError('Only a prepared experiment may start; inspect existing processes before recovery')
    lock = (out / 'driver.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if sha(RUNTIME / 'python/sts2rl/train.py') != state['trainer_sha256']:
        raise ValueError('Trainer changed after preparation')
    settings = read(ROOT / 'artifacts/local-runtime.json')
    require_engine(settings)
    if state.get('engine_sha256') and sha(engine_dll()) != state['engine_sha256']:
        raise ValueError('Engine changed after preparation')
    if sha(Path(__file__)) != state['driver_sha256']:
        raise ValueError('Driver changed after preparation')
    started = time.time()
    state.update(state='running', started_at=started, driver_pid=os.getpid(),
                 training_deadline=started + state['train_seconds'],
                 evaluation_deadline=started + state['train_seconds'] + state['eval_reserve_seconds'])
    write_json(out / 'status.json', state)
    children = {}
    active = None
    try:
        for arm in state['arms']:
            env = dict(os.environ, STSLAB_TRAIN_DEADLINE=str(state['training_deadline']))
            cmd = [sys.executable, str(ROOT / 'scripts/lab.py'), 'train', '--config', arm['config'],
                   '--run-dir', arm['run'], '--resume', '--note',
                   state.get('training_note', 'Bounded continuation with independent evaluation')]
            process = launch(cmd, out / f"{arm['name']}-train.console.log", env)
            children[arm['name']] = process
            arm.update(state='training', launcher_pid=process.pid)
        last_print = 0
        while True:
            now = time.time()
            for arm in state['arms']:
                process = children[arm['name']]
                if arm['state'] != 'training':
                    continue
                rows, malformed = read_lines(Path(arm['run']) / 'log.jsonl', limit=10000)
                if malformed:
                    request_stop(arm, 'malformed_training_log_requires_review')
                if rows:
                    rec = rows[-1]
                    arm['progress'] = {k: rec.get(k) for k in ('version', 'total_steps', 'sps', 'time',
                        'nan_skipped', 'stuck', 'run_floor_mean', 'run_win_rate', 't_collect', 't_learn', 'lag')}
                    if any(r.get('nan_skipped', 0) for r in rows):
                        request_stop(arm, 'nonfinite_update_requires_review')
                    if any(r.get('stuck', 0) for r in rows):
                        request_stop(arm, 'stuck_episode_requires_review')
                if (out / 'STOP_REQUEST').exists():
                    request_stop(arm, 'experiment_stop_requested')
                if process.poll() is not None:
                    arm.update(training_ended_at=now, returncode=process.returncode)
                    arm['stop'] = read(Path(arm['run']) / 'training-stop.json')
                    rows, malformed = read_lines(Path(arm['run']) / 'log.jsonl', limit=1)
                    if process.returncode or not rows:
                        arm.update(state='failed', error='Training exited abnormally or produced no updates')
                        continue
                    info = checkpoint_info(Path(arm['run']) / 'latest.pt', verify=True)
                    arm['final_checkpoint'] = {k: v for k, v in info.items() if k != 'config'}
                    if info['version'] != rows[-1]['version'] or info['total_steps'] != rows[-1]['total_steps']:
                        arm.update(state='failed', error='Final checkpoint does not match completed update log')
                        continue
                    arm['state'] = 'trained'
                    snap = freeze(arm, 'final')
                    enqueue(state, arm, 'final', snap, state['final_runs'], state['validation_prefix'], priority=-1)
                    continue
                if rows and now < state['training_deadline']:
                    for threshold in state['milestone_steps']:
                        phase = f'step{threshold}'
                        if phase in arm['milestones'] or rec['total_steps'] < threshold:
                            continue
                        snap = freeze(arm, phase, threshold)
                        if snap:
                            arm['milestones'][phase] = snap
                            n = state.get('milestone_runs_by_steps', {}).get(str(threshold),
                                state['milestone_runs'] if threshold < 20_000_000 else state['final_runs'])
                            enqueue(state, arm, phase, snap, n, state['validation_prefix'])
            if active:
                process, job = active
                if process.poll() is not None:
                    job.update(returncode=process.returncode, ended_at=now)
                    try:
                        if process.returncode:
                            raise RuntimeError(f'Evaluator exited {process.returncode}')
                        job['result'] = evaluate_result(job)
                        job['state'] = 'completed'
                    except Exception as exc:
                        job.update(state='failed', error=str(exc))
                    active = None
                    maybe_confirm(state)
            maybe_final_confirm(state)
            if now >= state['evaluation_deadline']:
                if active:
                    process, job = active
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
                    job.update(state='budget_expired', ended_at=time.time())
                    active = None
                for job in state['evaluations']:
                    if job['state'] == 'queued':
                        job['state'] = 'budget_expired'
            if active is None and now < state['evaluation_deadline']:
                queue = sorted((j for j in state['evaluations'] if j['state'] == 'queued'), key=lambda j: j['priority'])
                if queue:
                    job = queue[0]
                    cmd = [sys.executable, str(ROOT / 'scripts/lab.py'), 'eval', '--ckpt', job['checkpoint'],
                           '--out', job['out'], '--runs', str(job['runs']), '--seed-prefix', job['seed_prefix'],
                           '--device', state['evaluation_device'], '--envs', '8']
                    process = launch(cmd, out / f"{job['arm']}-{job['phase']}-eval.console.log")
                    job.update(state='running', pid=process.pid, started_at=now)
                    active = (process, job)
            state['observed_at'] = time.time()
            write_json(out / 'status.json', state)
            if now - last_print >= 60:
                print(json.dumps({'time': now, 'state': state['state'],
                      'arms': [{k: a.get(k) for k in ('name', 'state', 'progress')} for a in state['arms']],
                      'evaluation': None if active is None else {k: active[1][k] for k in ('arm', 'phase', 'runs')}},
                      ensure_ascii=False), flush=True)
                last_print = now
            if all(p.poll() is not None for p in children.values()) and active is None and not any(
                    j['state'] == 'queued' for j in state['evaluations']):
                break
            time.sleep(5)
        complete = all(a['state'] == 'trained' and
                       ((not state.get('require_full_step_budget') and a.get('stop', {}).get('reason') == 'deadline') or
                        a.get('final_checkpoint', {}).get('total_steps', 0) >= state['max_cumulative_steps'])
                       and 'stop_requested_reason' not in a for a in state['arms']) and all(
                           j['state'] == 'completed' for j in state['evaluations'])
        if state.get('post_final_confirmation'):
            complete = complete and state['final_confirmation']['state'] in ('completed','skipped_zero_final_wins')
        state.update(state='completed' if complete else 'needs_review', ended_at=time.time())
        write_json(out / 'status.json', state)
        print(f"Experiment {name}: {state['state']}", flush=True)
        return 0 if complete else 2
    except BaseException as exc:
        state.update(state='driver_failed', error=repr(exc), observed_at=time.time())
        for arm in state['arms']:
            if arm['name'] in children and children[arm['name']].poll() is None:
                request_stop(arm, 'driver_exception')
        if active and active[0].poll() is None:
            os.killpg(active[0].pid, signal.SIGTERM)
        write_json(out / 'status.json', state)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('prepare')
    p.add_argument('--name', default='a10-round2')
    p.add_argument('--parent-plan', default=str(ROOT / 'configs/ironclad-round2-plan.json'))
    p.add_argument('--train-hours', type=float, default=7)
    p.add_argument('--eval-hours', type=float, default=1)
    p.add_argument('--max-steps', type=int, default=50_000_000)
    p.add_argument('--milestones', type=lambda s: [int(v) for v in s.split(',') if v],
                   default=[6_000_000, 10_000_000, 20_000_000, 30_000_000, 40_000_000])
    p.add_argument('--milestone-runs', type=int, default=128)
    p.add_argument('--final-runs', type=int, default=256)
    p.add_argument('--confirm-runs', type=int, default=512)
    p = sub.add_parser('run')
    p.add_argument('--name', default='a10-round2')
    args = parser.parse_args()
    if args.command == 'prepare':
        prepare(args)
        return 0
    return run(args.name)


if __name__ == '__main__':
    raise SystemExit(main())
