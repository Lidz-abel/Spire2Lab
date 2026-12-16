"""Bounded single-learner PPO continuation, with paired evaluations.

Use one GPU by default, or assign additional GPUs to local rollout actors.
"""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

from lab import ROOT, RUNTIME, engine_dll, require_engine, write_json
from long_run import checkpoint_info, evaluate_result, launch, paired_outcomes, read, sha


class UpdateLog:
    """Read completed JSONL records once, including a final update on exit."""
    def __init__(self, run):
        self.path = Path(run) / 'log.jsonl'
        self.offset = 0
        self.latest = None

    def poll(self, full_audit=False, finished=False):
        try:
            stream = self.path.open('rb')
        except FileNotFoundError:
            return False
        changed = False
        with stream:
            stream.seek(self.offset)
            for line in stream:
                if not line.endswith(b'\n'):
                    require(not finished, 'Incomplete final learner record')
                    break
                row = json.loads(line)
                require(not row['nan_skipped'], 'Nonfinite learner update')
                if full_audit:
                    targets = row['health']['targets']['groups']['all']
                    require(targets['nonfinite'] == 0 and targets['n'] == row['curriculum_audit']['accepted_steps'],
                            'Invalid audited PPO targets')
                self.latest = row
                self.offset += len(line)
                changed = True
        return changed


def require(condition, message):
    if not condition:
        raise ValueError(message)


class GpuBusy(ValueError):
    pass


def assert_idle(uuid):
    """Inspect only the assigned UUID; other devices may legitimately be busy."""
    args = ['nvidia-smi', '-i', uuid]
    inventory = subprocess.check_output(args + ['--query-gpu=uuid,memory.used', '--format=csv,noheader,nounits'], text=True).strip()
    fields = [s.strip() for s in inventory.split(',')]
    require(len(fields) == 2 and fields[0] == uuid, f'Unexpected GPU inventory: {inventory}')
    if int(fields[1]) >= 256:
        raise GpuBusy(f'Assigned GPU in use: {inventory} MiB')
    processes = subprocess.check_output(args + ['--query-compute-apps=pid,gpu_uuid,used_memory', '--format=csv,noheader,nounits'], text=True).strip()
    if processes:
        raise GpuBusy(f'Assigned GPU already has compute processes: {processes}')


def check_gpu_capacity(uuid, proposal):
    minimum = proposal.get('shared_gpu_min_free_mib')
    if minimum is None:
        assert_idle(uuid)
        return
    require(type(minimum) is int and minimum > 0, 'Expected a positive shared GPU memory threshold')
    report = subprocess.check_output(
        ['nvidia-smi', '-i', uuid, '--query-gpu=uuid,compute_mode,memory.free',
         '--format=csv,noheader,nounits'], text=True).strip()
    fields = [field.strip() for field in report.split(',')]
    require(len(fields) == 3 and fields[0] == uuid, f'Unexpected GPU inventory: {report}')
    require(fields[1].lower() == 'default', f'GPU compute mode does not allow shared training: {report}')
    if int(fields[2]) < minimum:
        raise GpuBusy(f'Shared GPU has {fields[2]} MiB free, waiting for {minimum} MiB')


def sources():
    paths = list((RUNTIME / 'python').rglob('*.py'))
    paths += [RUNTIME / 'tools/ability_test.py']
    paths += [ROOT / 'scripts' / n for n in ('single_gpu.py', 'lab.py', 'engine_fixes.py',
              'long_run.py', 'three_gpu.py', 'monitor.py', 'audit_curriculum.py', 'audit_round6_stages.py')]
    return {str(p.relative_to(ROOT)): sha(p) for p in paths}


def outcomes(job):
    rows = [json.loads(line) for p in Path(job['out']).glob('runs_s*.jsonl') for line in p.read_text().splitlines()]
    result = {r['seed']: bool(r['win']) for r in rows}
    expected = {f"{job['seed_prefix']}{i:04d}" for i in range(job['runs'])}
    require(len(rows) == len(result) and set(result) == expected, 'Exact evaluation seed membership mismatch')
    return result


def deteriorated(candidate, baseline):
    pair = paired_outcomes(candidate, baseline)
    return pair['win_rate_difference'] < 0 and pair['exact_two_sided_p'] < .01


def gpu_uuids(proposal):
    devices = [proposal['gpu_uuid'], *proposal.get('actor_gpu_uuids', [])]
    require(len(set(devices)) == len(devices), 'GPU roles must use distinct UUIDs')
    return devices


def ema_checkpoint(checkpoint, output):
    """Export inference weights without modifying the resumable PPO checkpoint."""
    import torch
    blob = torch.load(checkpoint, map_location='cpu', weights_only=False)
    require(bool(blob.get('ema')), 'Checkpoint has no EMA')
    exported = {k: blob[k] for k in ('version', 'progress', 'config', 'obs_format',
                'vocab_n', 'total_steps', 'content_names', 'catalog_version') if k in blob}
    exported['state'] = {k: blob['ema'][k].to(t.dtype) if k in blob['ema'] else t
                         for k, t in blob['state'].items()}
    exported.update(weights='ema', src=str(checkpoint))
    tmp = output.with_suffix('.tmp')
    torch.save(exported, tmp)
    tmp.replace(output)


def prepare(name, proposal):
    require(re.fullmatch(r'[a-z0-9_-]+', name), 'Invalid experiment name')
    out = ROOT / 'artifacts' / name
    require(not out.exists(), 'Experiment already exists; inspect it instead of overwriting')
    require_engine(read(ROOT / 'artifacts/local-runtime.json'))
    p = read(proposal)
    require(type(p['blocks']) is int and p['blocks'] > 0 and
            type(p['added_steps_per_block']) is int and p['added_steps_per_block'] > 0,
            'Expected positive integer block count and decision budget')
    p.setdefault('full_curriculum_audit', False)
    info = checkpoint_info(p['parent_checkpoint'], verify=True)
    if 'block_targets' in p:
        targets = p['block_targets']
        require(len(targets) == p['blocks'] and all(type(t) is int for t in targets)
                and all(a < b for a, b in zip([info['total_steps'], *targets[:-1]], targets)),
                'Expected increasing cumulative block targets')
    training_config(info, p, 'block1', 'preview', p['added_steps_per_block'])
    require(info['sha256'] == p['parent_sha256'], 'Parent hash mismatch')
    devices = gpu_uuids(p)
    if not p.get('wait_for_gpu', False):
        for uuid in devices:
            check_gpu_capacity(uuid, p)
    out.mkdir(parents=True)
    parent = out / 'parent.pt'
    shutil.copyfile(p['parent_checkpoint'], parent)
    require(sha(parent) == info['sha256'], 'Parent copy mismatch')
    state = {'name': name, 'state': 'prepared', 'proposal': p, 'created_at': time.time(),
             'parent_checkpoint': str(parent), 'parent': {k: v for k, v in info.items() if k != 'config'},
             'sources': sources(), 'engine_sha256': sha(engine_dll()), 'arms': [], 'evaluations': [],
             'validation_prefix': f'STSLAB_{name.upper()}_VALID_',
             'confirmation_prefix': f'STSLAB_{name.upper()}_CONFIRM_'}
    for relative in state['sources']:
        dest = out / 'frozen-sources' / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, dest)
    write_json(out / 'plan.json', state)
    write_json(out / 'status.json', state)
    return state


def training_config(parent, proposal, phase, run, added):
    cfg = parent['config'].copy()
    overrides = proposal.get('training_overrides', {})
    require(not (overrides.keys() - {'actors', 'envs_per_actor', 'boss_act_probs', 'second_boss_share',
                                     'lr', 'muon_lr', 'batch_steps', 'run_fraction'}),
            'Unknown training override')
    if 'second_boss_share' in overrides:
        share = overrides['second_boss_share']
        require(type(share) in (int, float) and 0 <= share <= 1, 'second_boss_share must be a probability')
    cfg.update(overrides)
    for key in ('actors', 'envs_per_actor'):
        require(type(cfg[key]) is int and cfg[key] > 0, f'Expected positive integer {key}')
    probs = cfg['boss_act_probs']
    require(len(probs) == 3 and all(0 <= v <= 1 for v in probs) and abs(sum(probs) - 1) < 1e-8,
            'Boss sampling probabilities must sum to one')
    cfg.update(run_dir=str(run), actor_device='cuda:0', learner_device='cuda:0',
               seed=proposal.get('training_seed', 707) + int(phase.removeprefix('block')) - 1,
               total_steps=parent['total_steps'] + added, save_every=8)
    actor_cards = len(gpu_uuids(proposal)) - 1
    if actor_cards:
        require(cfg['actors'] >= actor_cards, 'Need at least one actor per sampling GPU')
        cfg['actor_devices'] = ','.join(f'cuda:{1 + rank % actor_cards}' for rank in range(cfg['actors']))
    else:
        cfg.pop('actor_devices', None)
    return cfg


class Experiment:
    def __init__(self, name):
        self.out = ROOT / 'artifacts' / name
        self.state = read(self.out / 'status.json')
        require(self.state.get('state') == 'prepared', 'Only a prepared experiment may start')
        self.p = self.state['proposal']
        self.full_audit = self.p.get('full_curriculum_audit', True)  # old prepared plans recorded full traces
        self.devices = gpu_uuids(self.p)
        self.env = dict(os.environ, CUDA_VISIBLE_DEVICES=','.join(self.devices),
                        CUDA_DEVICE_ORDER='PCI_BUS_ID', STSLAB_CURRICULUM_AUDIT=str(int(self.full_audit)))
        self.active = None

    def save(self, **updates):
        self.state.update(updates)
        write_json(self.out / 'status.json', self.state)

    def unchanged(self):
        require(sources() == self.state['sources'], 'Frozen execution source changed')
        require_engine(read(ROOT / 'artifacts/local-runtime.json'))
        require(sha(engine_dll()) == self.state['engine_sha256'], 'Engine changed')
        require(sha(self.state['parent_checkpoint']) == self.state['parent']['sha256'], 'Parent changed')

    def execute(self, command, log, hours, arm=None):
        while True:
            try:
                for uuid in self.devices:
                    check_gpu_capacity(uuid, self.p)
                break
            except GpuBusy as busy:
                if not self.p.get('wait_for_gpu', False):
                    raise
                self.save(state='waiting_for_gpu', gpu_wait_reason=str(busy))
                require(not (self.out / 'STOP_REQUEST').exists(), 'Experiment stop requested')
                time.sleep(30)
        if self.state['state'] == 'waiting_for_gpu':
            self.save(state='running', gpu_wait_reason=None)
        require(shutil.disk_usage(ROOT).free > 8 * 1024**3, 'Less than 8 GiB disk free')
        deadline = time.time() + hours * 3600
        env = dict(self.env, STSLAB_TRAIN_DEADLINE=str(deadline - 120)) if arm else self.env
        self.active = launch(command, self.out / log, env)
        self.save(active_pid=self.active.pid, active_log=str(self.out / log))
        last_progress = time.time()
        updates = UpdateLog(arm['run']) if arm else None
        while self.active.poll() is None:
            if (self.out / 'STOP_REQUEST').exists():
                if arm:
                    (Path(arm['run']) / 'STOP_REQUEST').write_text('experiment_stop_requested\n')
                raise RuntimeError('Experiment stop requested')
            require(time.time() < deadline, 'Stage wall-time budget exhausted')
            require(shutil.disk_usage(ROOT).free > 4 * 1024**3, 'Less than 4 GiB disk free')
            if updates is not None:
                if updates.poll(self.full_audit):
                    arm['progress'] = {k: updates.latest.get(k) for k in ('version', 'total_steps', 'sps', 'time', 'nan_skipped', 'stuck')}
                    last_progress = time.time()
                    self.save()
                require(time.time() - last_progress < 1200, 'No learner progress for 20 minutes')
            time.sleep(5)
        code = self.active.returncode
        self.active = None
        self.save(active_pid=None)
        require(code == 0, f'Stage exited with code {code}; see {log}')
        if updates is not None:
            updates.poll(self.full_audit, finished=True)
            if updates.latest:
                arm['progress'] = {k: updates.latest.get(k) for k in
                                   ('version', 'total_steps', 'sps', 'time', 'nan_skipped', 'stuck')}
        # Native processes may need a short moment to release CUDA contexts.
        time.sleep(3)
        return updates.latest if updates is not None else None

    def train(self, phase, parent, added):
        info = checkpoint_info(parent)
        run = ROOT / 'runs' / f"{self.state['name']}-{phase}"
        require(not run.exists(), 'Training directory already exists')
        run.mkdir()
        cfg = training_config(info, self.p, phase, run, added)
        if self.state.get('curriculum_review', {}).get('increased_full_runs'):
            cfg['run_fraction'] = 0.625
        config = self.out / f'{phase}-config.json'
        write_json(config, cfg)
        shutil.copyfile(parent, run / 'latest.pt')
        require(sha(run / 'latest.pt') == info['sha256'], 'Branch copy mismatch')
        write_json(run / 'launch-config.json', info['config'])
        write_json(run / 'branch-provenance.json', {'parent_checkpoint': str(parent), 'parent_sha256': info['sha256'],
                   'snapshot_pools_restored': False,
                   'changes': {k: [info['config'].get(k), v] for k, v in cfg.items() if info['config'].get(k) != v}})
        arm = {'name': phase, 'run': str(run), 'config': str(config), 'config_sha256': sha(config),
               'parent': info, 'target_steps': cfg['total_steps'], 'state': 'training'}
        self.state['arms'].append(arm)
        self.save(phase=phase)
        latest = self.execute([sys.executable, str(ROOT / 'scripts/lab.py'), 'train', '--config', str(config),
                      '--run-dir', str(run), '--resume', '--note',
                      'Single-learner PPO continuation with restored optimizer and paired evaluation'],
                     f'{phase}-train.console.log', self.p['train_hours_per_block'], arm)
        # Keep a cheap boundary check; full curriculum archive audits can be
        # performed later without delaying the next training block.
        final = checkpoint_info(run / 'latest.pt', verify=True)
        require(latest, 'No completed learner update')
        require(final['total_steps'] >= cfg['total_steps'], 'Training decision budget incomplete')
        require((final['version'], final['total_steps']) == (latest['version'], latest['total_steps']),
                'Final checkpoint/update mismatch')
        audit = {'audit': 'checkpoint_boundary_passed', 'full_archive_audit': 'deferred' if self.full_audit else 'not_collected',
                 'checkpoint': {k: v for k, v in final.items() if k != 'config'}}
        write_json(self.out / f'{phase}-audit.json', audit)
        arm.update(state='verified', audit=str(self.out / f'{phase}-audit.json'))
        snapshot = run / 'snapshot-final.pt'
        shutil.copyfile(run / 'latest.pt', snapshot)
        require(sha(snapshot) == audit['checkpoint']['sha256'], 'Frozen checkpoint copy mismatch')
        self.save()
        return str(snapshot)

    def evaluate(self, label, checkpoint, confirmation=False, weights='raw'):
        info = checkpoint_info(checkpoint)
        source = str(checkpoint)
        if weights == 'ema':
            checkpoint = self.out / f"ema-{info['sha256']}.pt"
            if not checkpoint.exists():
                ema_checkpoint(source, checkpoint)
        count = self.p['confirmation_runs'] if confirmation else self.p['validation_runs']
        prefix = self.state['confirmation_prefix' if confirmation else 'validation_prefix']
        job = {k: info[k] for k in ('sha256', 'version', 'total_steps')}
        job.update(checkpoint=str(checkpoint), source_checkpoint=source, weights=weights,
                   out=str(ROOT / 'artifacts' / f"eval-{self.state['name']}-{label}"),
                   runs=count, seed_prefix=prefix, engine_sha256=self.state['engine_sha256'], label=label, state='running')
        if weights == 'ema':
            job['sha256'] = sha(checkpoint)
        self.state['evaluations'].append(job)
        self.save(phase=f'eval-{label}')
        command = [sys.executable, str(ROOT / 'scripts/lab.py'), 'eval', '--ckpt', str(checkpoint),
                   '--out', job['out'], '--runs', str(count), '--seed-prefix', prefix, '--device', 'cuda:0', '--envs', '8']
        if weights == 'ema':
            command += ['--weights', weights]
        if len(self.devices) > 1:
            command += ['--shard-uuids', *self.devices]
        self.execute(command, f'{label}-eval.console.log', 3 if confirmation else 1)
        job['result'] = evaluate_result(job)
        if self.p.get('ema_milestones'):
            rows = (json.loads(line) for f in Path(job['out']).glob('runs_s*.jsonl')
                    for line in f.read_text().splitlines())
            job['result']['reach_first_final_boss'] = sum(
                any(c['act'] == 2 and c['room'] == 'Boss' for c in r['combats']) for r in rows)
        outcomes(job)
        job['state'] = 'completed'
        self.save()
        return job

    def cleanup(self):
        if self.active is None:
            return
        # Only this driver's process group. Never use pkill or a GPU-wide kill.
        for sig, timeout in ((signal.SIGTERM, 30), (signal.SIGKILL, 10)):
            try:
                os.killpg(self.active.pid, sig)
            except ProcessLookupError:
                break
            try:
                self.active.wait(timeout=timeout)
                # The launcher may exit before its native grandchildren.
                try:
                    os.killpg(self.active.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                break
            except subprocess.TimeoutExpired:
                pass
        self.active = None

    def run(self):
        with ExitStack() as locks:
            paths = [self.out / 'driver.lock', *(ROOT / 'artifacts' / f'{uuid}.lock' for uuid in sorted(self.devices))]
            for path in paths:
                lock = locks.enter_context(path.open('a'))
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
            self.save(state='running', started_at=time.time(), driver_pid=os.getpid())
            try:
                self.unchanged()
                parent = self.state['parent_checkpoint']
                # User explicitly requested direct formal training on the
                # already validated local runtime; no separate smoke gate.
                checkpoint = parent
                current = self.state['parent']['total_steps']
                candidates = []
                routine = []
                weight_type = 'raw'
                for number in range(1, self.p['blocks'] + 1):
                    phase = f'block{number}'
                    added = self.p['added_steps_per_block']
                    if self.p.get('absolute_milestones'):
                        added = self.state['parent']['total_steps'] + number * added - current
                    if 'block_targets' in self.p:
                        added = self.p['block_targets'][number - 1] - current
                    target = current + added
                    checkpoint = self.train(phase, checkpoint, added)
                    if number == 1:
                        baseline = self.evaluate('baseline', parent)
                        baseline_outcomes = outcomes(baseline)
                        candidates.append(baseline)
                        if self.p.get('ema_milestones'):
                            ema = self.evaluate('baseline-ema', parent, weights='ema')
                            candidates.append(ema)
                            weight_type = max(candidates, key=lambda j: j['result']['wins'])['weights']
                            self.save(routine_evaluation_weights=weight_type)
                    label = phase if weight_type == 'raw' else phase + '-ema'
                    job = self.evaluate(label, checkpoint, weights=weight_type)
                    current = job['total_steps']
                    candidate_outcomes = outcomes(job)
                    best = max(candidates, key=lambda item: item['result']['wins'])
                    pair = paired_outcomes(candidate_outcomes, baseline_outcomes)
                    best_pair = pair if best is baseline else paired_outcomes(candidate_outcomes, outcomes(best))
                    candidates.append(job)
                    routine.append(job)
                    if target in self.p.get('ema_milestones', []):
                        other = 'ema' if weight_type == 'raw' else 'raw'
                        label = phase if other == 'raw' else phase + '-ema'
                        candidates.append(self.evaluate(label, checkpoint, weights=other))
                    if target == self.p.get('curriculum_review_target') and len(routine) >= 3:
                        reference = next(c for c in candidates if c['source_checkpoint'] == str(parent)
                                         and c['weights'] == weight_type)['result']
                        recent = [j['result'] for j in routine[-3:]]
                        change = all(r['wins'] <= reference['wins'] for r in recent) and (
                            sum(r['reach_first_final_boss'] for r in recent) <
                            len(recent) * reference['reach_first_final_boss'])
                        self.save(curriculum_review={'target': target, 'increased_full_runs': change})
                    self.save(**{f'{phase}_paired': pair, f'{phase}_vs_previous_best': dict(best_pair, control=best['label'])})
                    if number == 1 and self.p['blocks'] == 1:
                        self.save(second_block='outside_requested_budget')
                    if (number == 1 and self.p['blocks'] > 1 and self.p.get('stop_on_deterioration', True)
                            and deteriorated(candidate_outcomes, baseline_outcomes)):
                        self.save(second_block='skipped_clear_paired_deterioration')
                        break
                # Baseline wins ties; otherwise earlier checkpoint wins ties.
                selected = max(candidates, key=lambda j: j['result']['wins'])
                self.save(selected_label=selected['label'], selected_sha256=selected['sha256'])
                if selected is baseline:
                    if self.p.get('ema_milestones'):
                        control = self.evaluate('parent-confirmation', parent, True)
                        self.save(confirmation={'baseline_retained': True, 'parent': control['result']})
                    else:
                        self.save(confirmation='skipped_baseline_retained')
                else:
                    candidate = self.evaluate('selected-confirmation', selected['source_checkpoint'], True,
                                              weights=selected['weights'])
                    control = self.evaluate('parent-confirmation', parent, True)
                    pair = paired_outcomes(outcomes(candidate), outcomes(control))
                    if self.p.get('ema_milestones'):
                        import numpy as np
                        n = pair['runs']
                        cw, pw = pair['candidate_only_wins'], pair['parent_only_wins']
                        draws = np.random.default_rng(1308).multinomial(n, [cw/n, pw/n, (n-cw-pw)/n], 20000)
                        pair['paired_bootstrap_95'] = np.quantile((draws[:, 0]-draws[:, 1])/n, [.025,.975]).tolist()
                    self.save(confirmation={'paired': pair, 'candidate': candidate['result'], 'parent': control['result'],
                              'improvement_supported': pair['win_rate_difference'] > 0 and pair['exact_two_sided_p'] < .05})
                self.unchanged()
                self.save(state='completed', ended_at=time.time(), phase='finished')
            except BaseException as exc:
                self.cleanup()
                self.save(state='failed', ended_at=time.time(), error=f'{type(exc).__name__}: {exc}', active_pid=None)
                raise


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'run'))
    parser.add_argument('--name', required=True)
    parser.add_argument('--proposal')
    args = parser.parse_args()
    if args.action == 'prepare':
        require(args.proposal, '--proposal is required for preparation')
        print(json.dumps(prepare(args.name, args.proposal), indent=2))
    else:
        Experiment(args.name).run()
