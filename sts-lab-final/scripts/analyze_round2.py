"""Descriptive diagnosis from frozen A10 evaluations, replays and training logs.

No policy changes or training. Review flags are not proofs of suboptimal actions.
"""
import gzip
import json
from collections import Counter, defaultdict
from pathlib import Path
import statistics

from lab import ROOT, write_json
from long_run import sha

VOCAB = (ROOT / 'runtime/alphadefect-v0.114.0/engine/catalog/vocab.txt').read_text().splitlines()


def avg(xs):
    return statistics.mean(xs) if xs else None


def load_runs(folder):
    meta = json.loads((folder / 'eval-manifest.json').read_text())
    assert meta['state'] == 'completed'
    assert sha(folder / 'checkpoint.pt') == meta['checkpoint_sha256']
    rows = [json.loads(line) for f in folder.glob('runs_s*.jsonl') for line in f.read_text().splitlines()]
    assert len(rows) == len({r['seed'] for r in rows}) == meta['runs']
    assert all(r['asc'] == 10 and r['character'] == 'IRONCLAD' and not r['stuck'] for r in rows)
    return rows


def encounters(rows):
    groups = defaultdict(list)
    deaths = Counter()
    fatal = Counter()
    for r in rows:
        cs = r['combats']
        last = cs[-1] if cs else None
        death = last if last and last['floor'] == r['floor'] and not r['win'] else None
        if not r['win']:
            deaths[f"act{death['act']+1}:{death['room']}" if death else 'noncombat'] += 1
            fatal[f"act{death['act']+1}:{death['encounter']}" if death else 'noncombat'] += 1
        boss3 = 0
        for i,c in enumerate(cs):
            won = not (i == len(cs)-1 and death is not None)
            data = {**c, 'won': won, 'seed': r['seed']}
            groups[f"act{c['act']+1}:{c['room']}"].append(data)
            if c['room'] == 'Boss':
                groups[f"act{c['act']+1}:{c['encounter']}"].append(data)
                if c['act'] == 2:
                    boss3 += 1
                    groups[f'act3:Boss#{boss3}'].append(data)
    result = {}
    for k, cs in sorted(groups.items()):
        high = [c for c in cs if c['hp'] / max(1,c['max_hp']) >= .8]
        result[k] = {'encounters': len(cs), 'wins': sum(c['won'] for c in cs),
                     'mean_entry_hp_fraction': avg([c['hp']/max(1,c['max_hp']) for c in cs]),
                     'mean_deck': avg([c['deck'] for c in cs]),
                     'mean_upgrades': avg([c['upgrades'] for c in cs]),
                     'mean_relics': avg([c['relics'] for c in cs]),
                     'mean_potions': avg([c['potions'] for c in cs]),
                     'high_hp_entries': len(high), 'high_hp_losses': sum(not c['won'] for c in high)}
    assert sum(deaths.values()) == sum(not r['win'] for r in rows)
    return {'deaths': dict(deaths), 'fatal_encounters': dict(fatal.most_common()), 'encounters': result}


def replay_diagnosis(folder, rows):
    counts = Counter()
    by_act = defaultdict(Counter)
    examples = defaultdict(list)
    final_fights = []
    picked, offered = Counter(), Counter()
    for r in rows:
        file = folder / 'A10/replays' / f"v{r['version']}_{r['seed']}.jsonl.gz"
        with gzip.open(file, 'rt') as f:
            header = json.loads(next(f))
            frames = [json.loads(line) for line in f if line.strip()]
        assert len(frames) == header['steps'] and header['seed'] == r['seed'] and header['version'] == r['version']
        combat = [x for x in frames if x['d'] == 1]
        last = r['combats'][-1] if r['combats'] else None
        final = [x for x in combat if x['g'][1] == r['floor']]
        if last and final and last['floor'] == r['floor']:
            x = final[-1]
            potions = [VOCAB[p[0]] for p in x['pot']]
            # Last recorded frame is BEFORE its selected action, not the post-death state.
            chosen = x['c'][x['a']]
            use_potion_last = chosen[0] == 3
            final_fights.append({'seed': r['seed'], 'act': last['act']+1, 'room': last['room'],
                'encounter': last['encounter'], 'floor': r['floor'], 'entry_hp': last['hp'],
                'entry_max_hp': last['max_hp'], 'deck': last['deck'], 'upgrades': last['upgrades'],
                'last_turn': x['g'][7], 'last_hp': x['g'][2], 'last_action': chosen[0],
                'last_frame_potions': potions, 'last_action_uses_potion': use_potion_last,
                'enemy_remaining': [{'name': VOCAB[e['n']], 'hp': e['hp'], 'max_hp': e['m']}
                                    for e in x['en'] if e['al']], 'replay': str(file.relative_to(ROOT))})
        for step,x in enumerate(frames):
            counts['decisions'] += 1
            act = x['g'][0] + 1
            chosen = x['c'][x['a']]
            key = VOCAB[chosen[1][1]] if chosen[1] else None
            if x['d'] == 7 and key == 'REST:HEAL':
                by_act[act]['heal'] += 1
                if x['g'][2] / max(1,x['g'][3]) >= .8 and any(c[1] and VOCAB[c[1][1]] == 'REST:SMITH' for c in x['c']):
                    by_act[act]['heal_at_80pct_with_smith'] += 1
                    if x['g'][2] == x['g'][3]:
                        by_act[act]['heal_at_full_hp_with_smith'] += 1
                    if len(examples['high_hp_heal']) < 8:
                        examples['high_hp_heal'].append({'seed':r['seed'],'step':step,'floor':x['g'][1],
                            'hp':x['g'][2],'max_hp':x['g'][3],'relics':[VOCAB[t[0]] for t in x['rel']]})
            if x['d'] == 7 and key == 'REST:SMITH':
                by_act[act]['smith'] += 1
            if x['d'] == 1:
                by_act[act]['combat_decisions'] += 1
                by_act[act][f'action_{chosen[0]}'] += 1
                living = [e for e in x['en'] if e['al']]
                by_act[act]['with_intent'] += any(e['it'] for e in living)
                by_act[act]['with_future_moves'] += any(any(m[1] > 0 for m in e['mv']) for e in living)
                legal = [c for c in x['c'] if c[0] == 2]
                if chosen[0] == 1 and legal:
                    by_act[act]['end_turn_with_legal_card'] += 1
                    by_act[act]['end_turn_with_energy_and_legal_card'] += x['g'][5] > 0
                    loss = x['pl']['et'][1]
                    by_act[act]['end_turn_legal_card_and_predicted_hp_loss'] += loss > 0
                    legal_ids = {c[1][1] for c in legal if c[1]}
                    blocks = [h for h in x['hand'] if h[0] in legal_ids and h[3] and h[5] > 0]
                    if loss > 0 and blocks:
                        by_act[act]['end_turn_with_legal_block_and_predicted_hp_loss'] += 1
                        if len(examples[f'unused_block_act{act}']) < 5:
                            examples[f'unused_block_act{act}'].append({'seed':r['seed'],'step':step,
                                'floor':x['g'][1],'hp':x['g'][2],'energy':x['g'][5],
                                'predicted_hp_loss':loss,'block_cards':[[VOCAB[h[0]],h[5]] for h in blocks]})
                    if len(examples['early_end_turn']) < 8:
                        examples['early_end_turn'].append({'seed':r['seed'],'step':step,'floor':x['g'][1],
                            'energy':x['g'][5],'hp':x['g'][2],'predicted_hp_loss':x['pl']['et'][1],
                            'cards':sorted({VOCAB[c[1][1]] for c in legal if c[1]})})
            if x['d'] == 8 and chosen[0] == 11:
                by_act[act]['shop_leave'] += 1
                if any(c[0] == 14 and c[1] and VOCAB[c[1][1]] == 'SHOP:CARD_REMOVAL' for c in x['c']):
                    by_act[act]['shop_leave_with_legal_removal'] += 1
        for card,values in r.get('cards',{}).items():
            if card != '_SCREEN':
                offered[card] += sum(values[:3])
                picked[card] += sum(values[3:])
    return {'counts':dict(counts),'by_act':dict(by_act),'examples':dict(examples),
            'fatal_fights':final_fights,
            'card_pick_rates': {k:{'offered':offered[k],'picked':picked[k],
                                'rate':picked[k]/offered[k] if offered[k] else None}
                                for k in sorted(offered)}}


def training_summary(rows):
    cur = defaultdict(lambda: [0,0,0,0,0])
    fresh = [0,0,0]
    boss_n, boss_w, real_n, real_w, probe_n = ([0,0,0] for _ in range(5))
    run_n = sum(r['run_episodes'] for r in rows)
    bosses = defaultdict(lambda:[0,0])
    for r in rows:
        for key,values in r['cur'].items():
            cur[key] = [a+b for a,b in zip(cur[key], values)]
        for i in range(3):
            fresh[i] += r['run_fresh_act'][i][1]
            for target,key in [(boss_n,'boss_n'),(boss_w,'boss_wins'),(real_n,'boss_real_n'),(real_w,'boss_real_wins'),(probe_n,'boss_probe_n')]:
                target[i] += r.get(key,[0,0,0])[i]
        for key,values in r['run_bosses'].items():
            bosses[key] = [a+b for a,b in zip(bosses[key],values)]
    total = sum(v[2] for v in cur.values())
    return {'updates':len(rows), 'version_range':[rows[0]['version'],rows[-1]['version']],
            'run_episodes':run_n, 'run_mean_floor':sum(r['run_floor_mean']*r['run_episodes'] for r in rows)/max(1,run_n),
            'run_win_rate_approx':sum(r['run_win_rate']*r['run_episodes'] for r in rows)/max(1,run_n),
            'run_fresh_steps_by_act':fresh, 'total_fresh_steps':total,
            'run_bosses':dict(bosses),
            'boss_n':boss_n,'boss_wins':boss_w,'boss_real_n':real_n,'boss_real_wins':real_w,'boss_probe_n':probe_n,
            'curriculum':{k:{'episodes':v[0],'steps':v[1],'fresh_steps':v[2],'wins':v[3],
                             'win_rate':v[3]/v[0] if v[0] else None,'fresh_fraction':v[2]/total}
                          for k,v in sorted(cur.items())},
            'metrics_mean': {k:avg([r[k] for r in rows if r.get(k) is not None]) for k in
                    ['loss_pi','loss_v','entropy','entropy_macro','approx_kl','clip_frac','fh_loss','lr_now','muon_lr','t_collect','t_learn']},
            'explained_variance_mean':{k:avg([r['health']['ev'][k] for r in rows]) for k in ['combat','macro']},
            'nan_skipped':sum(r['nan_skipped'] for r in rows),'stale_steps':sum(r['stale_steps'] for r in rows)}


def main():
    report = {'scope':'round2 fixed-seed diagnostic validation; descriptive, not causal', 'arms':{}}
    all_rows = {}
    for arm in ['control','boss']:
        folder = ROOT/'artifacts'/f'eval-a10-round2-{arm}-final'
        rows = load_runs(folder)
        all_rows[arm] = {r['seed']:r for r in rows}
        choices = Counter()
        for r in rows:
            choices.update(r['choices'])
        logs = [json.loads(line) for line in (ROOT/'runs'/f'a10-round2-{arm}'/'log.jsonl').read_text().splitlines()]
        data = {'summary':json.loads((folder/'summary.json').read_text()), **encounters(rows),
                'choices':dict(choices),'replay':replay_diagnosis(folder,rows),
                'training':{name:training_summary(sub) for name,sub in [('first100',logs[:100]),('last100',logs[-100:]),('all',logs)]}}
        report['arms'][arm] = data
        print(arm, json.dumps({k:data[k] for k in ['deaths','encounters']},ensure_ascii=False),flush=True)
    assert all_rows['control'].keys() == all_rows['boss'].keys()
    diffs = [all_rows['control'][k]['floor']-all_rows['boss'][k]['floor'] for k in all_rows['control']]
    report['paired_final'] = {'runs':len(diffs),'mean_floor_difference_control_minus_boss':avg(diffs),
        'control_deeper':sum(x>0 for x in diffs),'boss_deeper':sum(x<0 for x in diffs),'ties':sum(x==0 for x in diffs)}
    status = json.loads((ROOT/'artifacts/a10-round2/status.json').read_text())
    report['checkpoints'] = []
    for j in status['evaluations']:
        rows = load_runs(Path(j['out']))
        # Fixed first 128 seeds make all checkpoints directly comparable in sample membership.
        paired = [r for r in rows if int(r['seed'].rsplit('_',1)[1]) < 128]
        report['checkpoints'].append({'arm':j['arm'],'phase':j['phase'],'steps':j['total_steps'],
            'first128':{'runs':len(paired),'wins':sum(r['win'] for r in paired),
                        'mean_floor':avg([r['floor'] for r in paired]),
                        'act2':sum(r['act']>=1 for r in paired),'act3':sum(r['act']>=2 for r in paired)},
            **encounters(rows)})
    report['limitations'] = ['The two models and checkpoints reuse validation seeds; do not pool as independent runs.',
        'Encounter outcome follows evaluator final-combat attribution; noncombat terminal floors are kept separate.',
        'HP/deck associations and replay flags do not establish optimal actions or causal failure mechanisms.',
        'real Boss counts include probe snapshots and do not imply unique snapshot count or matching entry distribution.',
        'Training pooled snapshots were not persisted; their exact unique coverage cannot be recovered from these logs.']
    write_json(ROOT/'artifacts/a10-round2/diagnosis.json',report)


if __name__ == '__main__':
    main()
