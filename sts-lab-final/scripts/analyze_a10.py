"""Read-only diagnosis of the two v32 A10 cohorts and their actual replays.

Combat outcome attribution follows upstream evaluator.run_diagnostics: the final
combat is a loss when its floor matches a normal losing run's terminal floor.
Replay flags identify review candidates, not counterfactual optimal actions.
"""
import gzip
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path
import statistics

ROOT = Path(__file__).resolve().parents[1]
SETS = ['eval-start-final', 'eval-a10-fresh-20261129-01']
VOCAB = (ROOT/'runtime/alphadefect-v0.114.0/engine/catalog/vocab.txt').read_text().splitlines()


def mean(xs):
    return statistics.mean(xs) if xs else None


def analyze(names):
    runs = []
    for name in names:
        folder = ROOT/'artifacts'/name
        manifest = json.loads((folder/'eval-manifest.json').read_text())
        assert manifest['state'] == 'completed'
        assert manifest['checkpoint_sha256'] == hashlib.sha256((ROOT/'artifacts/eval-start-final/checkpoint.pt').read_bytes()).hexdigest()
        for f in folder.glob('runs_s*.jsonl'):
            for s in f.read_text().splitlines():
                r = json.loads(s)
                assert r['version'] == 32 and r['asc'] == 10 and not r['stuck']
                runs.append((name,r))
    assert len({r['seed'] for _,r in runs}) == len(runs)
    deaths, groups, choices = Counter(), defaultdict(list), Counter()
    replay = Counter()
    examples = defaultdict(list)
    all_cards = Counter()
    for name,r in runs:
        cs = r['combats']
        last = cs[-1] if cs else None
        if not r['win']:
            deaths[f"act{last['act']+1}:{last['room']}:{last['encounter']}" if last and last['floor']==r['floor'] else 'noncombat'] += 1
        for i,c in enumerate(cs):
            lost = i == len(cs)-1 and c['floor']==r['floor'] and not r['win']
            sample = {**c,'won':not lost,'seed':r['seed'],'dataset':name}
            groups[f"act{c['act']+1}:{c['room']}"] .append(sample)
            if c['room']=='Boss': groups[f"act{c['act']+1}:{c['encounter']}"] .append(sample)
        choices.update(r['choices'])
        f = ROOT/'artifacts'/name/'A10/replays'/f"v32_{r['seed']}.jsonl.gz"
        with gzip.open(f,'rt') as stream:
            head = json.loads(next(stream)); frames = [json.loads(s) for s in stream if s.strip()]
        assert len(frames)==head['steps']
        combat_frames = [x for x in frames if x.get('d')==1]
        final_frames = [x for x in combat_frames if x['g'][1]==r['floor']]
        if final_frames:
            replay['losing_runs_with_potion_in_last_combat_frame'] += bool(final_frames[-1]['pot'])
        for step,x in enumerate(frames):
            if x.get('d')==7:
                chosen = x['c'][x['a']]
                if chosen[0]==13 and chosen[1] and VOCAB[chosen[1][1]]=='REST:HEAL':
                    replay['heal_rest_choices'] += 1
                    if x['g'][2]/max(1,x['g'][3])>=.8:
                        replay['heal_rest_at_least_80pct_hp'] += 1
                        if any(c[0]==13 and c[1] and VOCAB[c[1][1]]=='REST:SMITH' for c in x['c']):
                            replay['heal_at_least_80pct_hp_with_smith_available'] += 1
            if x.get('d') != 1: continue
            replay['combat_decisions'] += 1
            chosen = x['c'][x['a']]
            replay[f'action_kind_{chosen[0]}'] += 1
            living = [e for e in x.get('en',[]) if e['al']]
            replay['frames_with_current_intent'] += any(e['it'] for e in living)
            replay['frames_with_future_move_plan'] += any(any(m[1]>0 for m in e['mv']) for e in living)
            if chosen[0]==2 and chosen[1]: all_cards[VOCAB[chosen[1][1]]] += 1
            legal_cards = [c for c in x['c'] if c[0]==2]
            if chosen[0]==1 and legal_cards:
                replay['end_turn_with_legal_card'] += 1
                if x['g'][5]>0:
                    replay['end_turn_with_energy_and_legal_card'] += 1
                if len(examples['end_turn_with_legal_card'])<8:
                    examples['end_turn_with_legal_card'].append({'seed':r['seed'],'dataset':name,'step':step,
                        'floor':x['g'][1],'turn':x['g'][7],'energy':x['g'][5],
                        'end_turn_predicted_hp_loss':x['pl'].get('et',[None,None])[1],
                        'legal_cards':sorted({VOCAB[c[1][1]] for c in legal_cards if c[1]})})
        if last and last['room']=='Boss' and last['act']==0 and last['floor']==r['floor'] and last['hp']/last['max_hp']>=.8:
            examples['act1_boss_death_with_high_start_hp'].append({'seed':r['seed'],'dataset':name,
                'encounter':last['encounter'],'hp':last['hp'],'max_hp':last['max_hp'],
                'deck':last['deck'],'upgrades':last['upgrades'],'potions_at_entry':last['potions'],
                'last_frame_potions':len(final_frames[-1]['pot']) if final_frames else None})
    assert replay['heal_rest_choices'] == choices['REST_SITE:REST_OPTION:REST:HEAL']
    assert sum(deaths.values()) == sum(not r['win'] for _,r in runs)
    summary = {}
    for key,items in sorted(groups.items()):
        summary[key] = {'encounters':len(items),'wins':sum(c['won'] for c in items),
            'win_rate':mean([c['won'] for c in items]),'mean_entry_hp_fraction':mean([c['hp']/c['max_hp'] for c in items]),
            'mean_deck':mean([c['deck'] for c in items]),'mean_upgrades':mean([c['upgrades'] for c in items]),
            'high_hp_entries':sum(c['hp']/c['max_hp']>=.8 for c in items),
            'high_hp_losses':sum(c['hp']/c['max_hp']>=.8 and not c['won'] for c in items)}
    return {'runs':len(runs),'wins':sum(r['win'] for _,r in runs),'mean_floor':mean([r['floor'] for _,r in runs]),
            'reached_act2':sum(r['act']>=1 for _,r in runs),'reached_act3':sum(r['act']>=2 for _,r in runs),
            'deaths':dict(deaths.most_common()),'encounter_results':summary,'choices':dict(choices),
            'replay_diagnostics':dict(replay),'most_played_cards':dict(all_cards.most_common(12)),
            'review_examples':dict(examples)}


def main():
    report = {'checkpoint_version':32,'datasets':{name:analyze([name]) for name in SETS},
              'combined':analyze(SETS),
              'limitations':['Descriptive association, not causal attribution to a card, route or action.',
                             'Ending a turn with a legal card can be correct; review flags are not error labels.',
                             'Entry HP is measured before a fight, not damage sustained during it.',
                             'Cohorts are now diagnostic validation data, not a future untouched test set.']}
    rows=[json.loads(s) for s in (ROOT/'runs/ironclad-start/log.jsonl').read_text().splitlines()]
    rows=[r for r in rows if r['version']<=32][-5:]
    assert [r['version'] for r in rows]==[28,29,30,31,32]
    slots=defaultdict(lambda:[0,0,0])
    for r in rows:
        for k,v in r['cur'].items():
            slots[k][0]+=v[0];slots[k][1]+=v[3];slots[k][2]+=v[2]
    report['last_5_updates_curriculum']={k:{'episodes':v[0],'wins':v[1],'fresh_steps':v[2],
        'win_rate':v[1]/v[0] if v[0] else None} for k,v in sorted(slots.items())}
    out=ROOT/'artifacts/a10-v32-diagnosis.json'
    out.write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    print(out)
    print(json.dumps({k:v for k,v in report['combined'].items() if k not in ['choices','review_examples','most_played_cards']},ensure_ascii=False,indent=2))
    print('curriculum',json.dumps(report['last_5_updates_curriculum']))


if __name__=='__main__':main()
