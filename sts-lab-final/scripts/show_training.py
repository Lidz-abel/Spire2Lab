"""Print a single-learner experiment's latest PPO updates and evaluations for tmux."""
import argparse
from datetime import datetime
from pathlib import Path

from monitor import ROOT, read_json, read_lines


def display(name):
    state = read_json(ROOT / 'artifacts' / name / 'status.json')
    print(f"{name}   {datetime.now():%Y-%m-%d %H:%M:%S %Z}")
    if not state:
        print('Preparing the experiment. The train window contains the startup log.')
        return
    print(state['state'], state.get('phase', ''), state.get('error', ''))
    if state.get('gpu_wait_reason'):
        print(state['gpu_wait_reason'])
    rows = []
    for arm in reversed(state['arms']):
        recent, _ = read_lines(Path(arm['run']) / 'log.jsonl', 10 - len(rows))
        rows = recent + rows
        if len(rows) == 10:
            break
    parent = state['parent']
    latest = rows[-1] if rows else parent
    plan = state['proposal']
    goal = (plan['block_targets'][-1] - parent['total_steps'] if plan.get('block_targets')
            else plan['blocks'] * plan['added_steps_per_block'])
    print(f"Cumulative decisions  {latest['total_steps']:,} / {parent['total_steps'] + goal:,}")
    print(f"Decisions  {latest['total_steps'] - parent['total_steps']:,} / {goal:,}"
          f"   PPO updates  {latest['version'] - parent['version']:,}")
    print(f"{'Time':8} {'Version':>7} {'SPS':>5} {'Policy loss':>11} {'Value loss':>10} {'Entropy':>8} {'KL':>7}")
    for row in rows:
        stamp = datetime.fromtimestamp(row['time']).strftime('%H:%M:%S')
        print(f"{stamp} {row['version']:7} {row['sps']:5.0f} {row['loss_pi']:11.4f}"
              f" {row['loss_v']:10.4f} {row['entropy']:8.4f} {row['approx_kl']:7.4f}")
    for job in state['evaluations']:
        result = job.get('result')
        score = f"{result['wins']}/{job['runs']} ({result['win_rate']:.2%})" if result else job['state']
        print(f"Eval  {job['label']:<23} {score}")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('name')
    display(parser.parse_args().name)
