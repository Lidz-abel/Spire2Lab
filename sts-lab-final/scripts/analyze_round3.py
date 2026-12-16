"""Read-only round-3 diagnosis using frozen evaluations and existing logs.

Writes derived evidence only; never starts training or changes a checkpoint.
"""
import json
from pathlib import Path

from analyze_round2 import avg, encounters, load_runs, replay_diagnosis, training_summary
from lab import ROOT, write_json
from long_run import evaluate_result


def main():
    out = ROOT / 'artifacts/a10-round3'
    audit = json.loads((out / 'final-audit.json').read_text())
    assert audit['audit'] == 'passed', audit['errors']
    assert all(a['added_steps'] >= 20_000_000 for a in audit['arms'])
    status = json.loads((out / 'status.json').read_text())
    report = {'scope': 'round3 diagnostic validation, not final untouched holdout',
              'arms': {}, 'evaluations': [], 'paired': {}}
    loaded = {}
    jobs = [{'arm': 'baseline', 'phase': 'baseline', 'runs': 256,
             'seed_prefix': status['validation_prefix'],
             **status['arms'][0]['parent'],
             'out': str(ROOT / 'artifacts/eval-a10-round3-baseline')}]
    jobs += status['evaluations']
    for job in jobs:
        folder = Path(job['out'])
        rows = load_runs(folder)
        loaded[job['arm'], job['phase']] = rows
        summary = evaluate_result(job)
        first128 = [r for r in rows if int(r['seed'].rsplit('_', 1)[1]) < 128]
        report['evaluations'].append({
            'arm': job['arm'], 'phase': job['phase'], 'summary': summary,
            'first128': {'runs': len(first128), 'wins': sum(r['win'] for r in first128),
                         'mean_floor': avg([r['floor'] for r in first128])},
            **encounters(rows)})
    for arm in ('control', 'late_boss'):
        rows = loaded[arm, 'final']
        logs = [json.loads(line) for line in
                (ROOT / f'runs/a10-round3-{arm}/log.jsonl').read_text().splitlines()]
        report['arms'][arm] = {
            'training': {name: training_summary(sub) for name, sub in
                         [('first100', logs[:100]), ('last100', logs[-100:]), ('all', logs)]},
            'replay': replay_diagnosis(ROOT / f'artifacts/eval-a10-round3-{arm}-final', rows)}
    for phase in ('final', 'confirmation'):
        a, b = ({r['seed']: r for r in loaded[arm, phase]} for arm in ('control', 'late_boss'))
        assert a.keys() == b.keys()
        only_a = sum(bool(a[s]['win']) and not b[s]['win'] for s in a)
        only_b = sum(bool(b[s]['win']) and not a[s]['win'] for s in a)
        report['paired'][phase] = {
            'runs': len(a), 'control_only_wins': only_a, 'late_boss_only_wins': only_b,
            'both_win': sum(bool(a[s]['win']) and bool(b[s]['win']) for s in a),
            'mean_floor_difference_late_minus_control': avg([b[s]['floor']-a[s]['floor'] for s in a])}
    report['limitations'] = [
        'Validation seeds are reused across checkpoints; do not pool them as independent trials.',
        'Confirmation was new at collection, but is now inspected diagnostic data, not final holdout.',
        'Two arms and rare wins do not establish a reproducible causal advantage.',
        'Replay flags and HP/deck statistics are candidates for counterfactual checks, not proofs of bad actions.',
        'Encounter outcomes use evaluator terminal-floor attribution, not an independent client replay.',
        'Actual unique training snapshot coverage cannot be recovered from these logs.']
    write_json(out / 'diagnosis.json', report)
    print(json.dumps({'audit': audit['audit'], 'paired': report['paired'],
                      'evaluations': [{k: e[k] for k in ('arm', 'phase', 'summary', 'deaths')}
                                      for e in report['evaluations']]}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
