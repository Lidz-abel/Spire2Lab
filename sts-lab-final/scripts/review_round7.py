"""Reproduce the R7 retrospective from closed logs; no training or GPU use."""
from collections import Counter, defaultdict
from datetime import datetime
from itertools import permutations
import json
from pathlib import Path
import statistics as stats
import sys

import numpy as np
try:
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
except ImportError:
    plt = None

from lab import ROOT, write_json
from long_run import read, sha, paired_outcomes

OUT = ROOT / 'artifacts/round7-review'
EXP = ROOT / 'artifacts/a10-round7-4090'


def mean(values):
    values = list(values)
    return stats.mean(values) if values else None


def stage(row):
    bosses = [c for c in row['combats'] if c['act'] == 2 and c['room'] == 'Boss']
    return 3 if row['win'] else 2 if len(bosses) >= 2 else 1 if bosses else 0


def paired_ci(candidate, parent):
    p = paired_outcomes(candidate, parent)
    n = p['runs']
    probs = np.array([p['candidate_only_wins'], p['parent_only_wins'], n-p['candidate_only_wins']-p['parent_only_wins']]) / n
    draws = np.random.default_rng(707).multinomial(n, probs, size=20000)
    p['paired_bootstrap_95_difference'] = np.quantile((draws[:,0]-draws[:,1])/n, [.025,.975]).tolist()
    p['bootstrap'] = '20000 paired seed resamples via multinomial; RNG=707; percentile interval'
    return p


def summarize(rows):
    n = len(rows)
    counts = Counter(stage(r) for r in rows)
    reach_first = n-counts[0];reach_second = counts[2]+counts[3]
    entry = defaultdict(list); encounter = defaultdict(lambda: {'entered':0,'won':0,'hp':[],'potions':[]})
    deaths = Counter();death_groups = Counter(); choices = Counter();cards = defaultdict(lambda:[0]*6)
    act_routes = defaultdict(Counter)
    for r in rows:
        choices.update(r['choices'])
        for k,v in r['cards'].items():cards[k]=[a+b for a,b in zip(cards[k],v)]
        bs = 0
        for i,c in enumerate(r['combats']):
            act_routes[str(c['act']+1)][c['room']] += 1
            fatal = not r['win'] and i == len(r['combats'])-1 and c['floor'] == r['floor']
            if fatal:
                deaths[f"{c['act']+1}:{c['room']}:{c['encounter']}"] += 1
                death_groups[f"act{c['act']+1}:{c['room']}"] += 1
            if c['room'] != 'Boss':continue
            if c['act']==2:bs+=1
            label = f"act{c['act']+1}" + (f'_boss{bs}' if c['act']==2 else '_boss')
            entry[label].append(c)
            k=f"{label}:{c['encounter']}";e=encounter[k];e['entered']+=1;e['won']+=int(not fatal)
            e['hp'].append(c['hp']/c['max_hp']);e['potions'].append(c['potions'])
    resource = {}
    for k,rs in entry.items():
        resource[k] = {'n':len(rs), 'hp_fraction':mean(c['hp']/c['max_hp'] for c in rs),
                       **{f:mean(c[f] for c in rs) for f in ('hp','max_hp','potions','deck','relics','upgrades')}}
    for k,e in encounter.items():
        e['win_rate']=e['won']/e['entered'];e['hp_fraction']=mean(e.pop('hp'));e['mean_potions']=mean(e.pop('potions'))
    return {'runs':n, 'wins':counts[3], 'mean_floor':mean(r['floor'] for r in rows),
            'deaths_by_act':dict(Counter(r['act']+1 for r in rows if not r['win'])),
            'reach_act2':sum(r['act']>=1 or r['win'] for r in rows),
            'reach_act3':sum(r['act']>=2 or r['win'] for r in rows),
            'failure_stage':{'before_first':counts[0], 'at_first':counts[1], 'at_second':counts[2], 'win':counts[3]},
            'reach_first':reach_first, 'reach_second':reach_second,
            'factor_rates':[reach_first/n,reach_second/reach_first,counts[3]/reach_second],
            'resources':resource, 'boss_encounters':dict(encounter), 'death_encounters':dict(deaths),
            'death_room_groups':dict(death_groups), 'choices':dict(choices), 'act_combat_entries':dict(act_routes),
            'cards':dict(cards)}


def training(arm):
    p=Path(arm['run']);rows=[json.loads(l) for l in (p/'log.jsonl').read_text().splitlines()]
    session=read(p/'monitor-session.json');audit=read(arm['audit']);cfg=read(arm['config'])
    assert session['state']=='completed' and session['returncode']==0
    assert sha(arm['config'])==arm['config_sha256']
    assert [r['version'] for r in rows]==list(range(arm['parent']['version']+1,rows[-1]['version']+1))
    assert rows[-1]['total_steps']>=arm['target_steps']
    assert sha(p/'snapshot-final.pt')==audit['checkpoint']['sha256']
    added=rows[-1]['total_steps']-arm['parent']['total_steps']
    cats=rows[-1]['curriculum_audit']['cumulative_by_category'];assert sum(cats.values())==added
    for r in rows:
        t=r['health']['targets']['groups']['all'];assert t['n']==r['curriculum_audit']['accepted_steps']
    metrics=['sps','loss_pi','loss_v','loss_v_macro','entropy','entropy_macro','entropy_map','approx_kl','clip_frac','t_collect','t_learn','epochs','run_win_rate','run_floor_mean','run_reach_act2','run_reach_act3','hl_beta','aux_win_loss','fh_loss']
    windows={label:{k:mean(r[k] for r in rs if r.get(k) is not None) for k in metrics} for label,rs in [('first50',rows[:50]),('last50',rows[-50:]),('all',rows)]}
    for label,rs in [('first50',rows[:50]),('last50',rows[-50:]),('all',rows)]:
        for field in ('combat','macro'):windows[label]['explained_variance_'+field]=mean(r['health']['ev'][field] for r in rs)
    targets=[r['health']['targets']['groups']['all'] for r in rows]
    elapsed=session['ended_at']-session['started_at']
    report={'updates':len(rows),'start_version':arm['parent']['version'],'end_version':rows[-1]['version'],
            'added_steps':added,'total_steps':rows[-1]['total_steps'],'seconds':elapsed,'effective_sps':added/elapsed,
            'start':datetime.fromtimestamp(session['started_at']).isoformat(),'end':datetime.fromtimestamp(session['ended_at']).isoformat(),
            'accepted_shares':{k:v/added for k,v in cats.items()}, 'windows':windows,
            'health_counts':{k:sum(r.get(k,0) for r in rows) for k in ('nan_skipped','stuck','stale_steps','dropped')},
            'target_min':min(t['min'] for t in targets),'target_max':max(t['max'] for t in targets),
            'target_nonfinite':sum(t['nonfinite'] for t in targets),'target_outside':sum(t['below']+t['above'] for t in targets),
            'changed_config':read(p/'branch-provenance.json')['changes'],
            'collect_fraction':sum(r['t_collect'] for r in rows)/sum(r['t_collect']+r['t_learn'] for r in rows),
            'actor_summaries':[read(p/f'curriculum-audit/actor-{i}-summary.json') for i in range(2)]}
    return report,rows


def main():
    OUT.mkdir(exist_ok=True)
    state=read(EXP/'status.json');assert state['state']=='completed'
    report={'scope':'Closed R7 retrospective; no new training, evaluation or policy-service promotion',
            'time':datetime.now().isoformat(),'sources_match_frozen':all(sha(ROOT/p)==h for p,h in state['sources'].items()),
            'driver_elapsed_hours':(state['ended_at']-state['started_at'])/3600,
            'started_at':datetime.fromtimestamp(state['started_at']).isoformat(),'ended_at':datetime.fromtimestamp(state['ended_at']).isoformat(),
            'training':{},'evaluation':{},'limitations':['Encounter/resource comparisons are descriptive and policy-dependent, not randomized same-state action comparisons.', 'No Windows client revalidation or new rollout performed.', 'Full compressed curriculum archive replay audit remains deferred; closed log and summary identities were checked.']}
    datasets={};jobs={}
    for job in state['evaluations']:
        p=Path(job['out']);m=read(p/'eval-manifest.json')
        assert m['state']=='completed' and m['engine_sha256']==state['engine_sha256']
        assert sha(p/'checkpoint.pt')==m['checkpoint_sha256']==job['sha256']
        rows=[json.loads(l) for f in p.glob('runs_s*.jsonl') for l in f.read_text().splitlines()]
        assert len(rows)==job['runs'] and {r['seed'] for r in rows}=={f"{job['seed_prefix']}{i:04d}" for i in range(job['runs'])}
        assert all(r['asc']==10 and r['character']=='IRONCLAD' and r['version']==job['version'] and not r['stuck'] for r in rows)
        assert sum(r['win'] for r in rows)==job['result']['wins']
        datasets[job['label']]={r['seed']:r for r in rows};jobs[job['label']]=job
        report['evaluation'][job['label']]={**summarize(rows),'result':job['result'],'elapsed_seconds':m['ended_at']-m['started_at']}
    c=datasets['selected-confirmation'];p=datasets['parent-confirmation'];assert c.keys()==p.keys()
    report['confirmation_paired']=paired_ci({s:r['win'] for s,r in c.items()},{s:r['win'] for s,r in p.items()})
    report['stage_paired']={label:paired_outcomes({s:fn(r) for s,r in c.items()},{s:fn(r) for s,r in p.items()}) for label,fn in [('reach_act2',lambda r:r['act']>=1 or r['win']),('reach_act3',lambda r:r['act']>=2 or r['win']),('reach_first',lambda r:stage(r)>=1),('reach_second',lambda r:stage(r)>=2)]}
    report['validation_paired']={label:paired_outcomes({s:r['win'] for s,r in datasets[label].items()},{s:r['win'] for s,r in datasets['baseline'].items()}) for label in ('block1','block2')}
    transition=np.zeros((4,4),int)
    for s in c:transition[stage(p[s]),stage(c[s])]+=1
    report['stage_transition_parent_rows_candidate_columns']=transition.tolist()
    report['stage_order']=['before_first','at_first','at_second','win']
    a=report['evaluation']['parent-confirmation']['factor_rates'];b=report['evaluation']['selected-confirmation']['factor_rates'];contrib=[0.,0.,0.]
    for perm in permutations(range(3)):
        x=a.copy()
        for i in perm:
            before=np.prod(x);x[i]=b[i];contrib[i]+=(np.prod(x)-before)/6
    report['descriptive_factor_decomposition_pp']=dict(zip(['reach_first','survive_first_given_entry','survive_second_given_entry'],[v*100 for v in contrib]))
    report['matched_entry_resources']={}
    for idx in [0,1]:
        diffs=[]
        for s in c:
            cb=[z for z in c[s]['combats'] if z['room']=='Boss' and z['act']==2];pb=[z for z in p[s]['combats'] if z['room']=='Boss' and z['act']==2]
            if len(cb)>idx and len(pb)>idx:diffs.append(cb[idx]['hp']/cb[idx]['max_hp']-pb[idx]['hp']/pb[idx]['max_hp'])
        report['matched_entry_resources'][f'boss{idx+1}']={'both_reach_seeds':len(diffs),'mean_hp_fraction_difference':mean(diffs),'limitation':'Matched seed, not matched deck/route/state'}
    report['example_cases']=[]
    for label,condition in [('gained_win',lambda x,y:x['win'] and not y['win']),('lost_win_early',lambda x,y:y['win'] and x['act']<2),('both_fail_second',lambda x,y:stage(x)==stage(y)==2)]:
        keys=sorted(s for s in c if condition(c[s],p[s]))[:2]
        for seed in keys:report['example_cases'].append({'category':label,'seed':seed,'selection':'first two matching seeds in lexicographic order; illustrative, not causal', 'parent':{k:p[seed][k] for k in ['win','floor','act','combats']},'candidate':{k:c[seed][k] for k in ['win','floor','act','combats']}})
    logs={}
    for arm in state['arms']:report['training'][arm['name']],logs[arm['name']]=training(arm)
    write_json(OUT/'review.json',report)
    if plt is None:
        print(json.dumps({k:report[k] for k in ['started_at','ended_at','driver_elapsed_hours','confirmation_paired','stage_paired','descriptive_factor_decomposition_pp','matched_entry_resources']},indent=2))
        print('Matplotlib unavailable; metrics saved, figures require plotting dependency.')
        return
    # Scientific exportable plots. Training curves are 20-update moving means.
    plt.rcParams.update({'font.size':10,'axes.spines.top':False,'axes.spines.right':False})
    fig,axes=plt.subplots(1,3,figsize=(16,4.6),layout='constrained')
    labels=['R6','R7 +20M','R7 +40M'];js=[jobs[n]['result'] for n in ['baseline','block1','block2']]
    y=np.array([j['win_rate']*100 for j in js]);ci=np.array([j['wilson_95'] for j in js])*100
    axes[0].errorbar(range(3),y,yerr=np.array([y-ci[:,0],ci[:,1]-y]),fmt='o-',capsize=5,color='#2477af');axes[0].set_xticks(range(3),labels);axes[0].set_title('Selection: 512 matched seeds');axes[0].set_ylabel('Full-run win rate (%)')
    for i,j in enumerate(js):axes[0].annotate(f"{j['wins']}/512",(i,y[i]),xytext=(0,8),textcoords='offset points',ha='center')
    ns=['parent-confirmation','selected-confirmation'];xs=np.arange(2)
    for i,n in enumerate(ns):
        j=jobs[n]['result'];lo,hi=j['wilson_95'];axes[1].errorbar(i,j['win_rate']*100,yerr=[[100*(j['win_rate']-lo)],[100*(hi-j['win_rate'])]],fmt='o',capsize=5,color=['#677889','#23956f'][i]);axes[1].annotate(f"{j['wins']}/2048",(i,j['win_rate']*100),xytext=(0,8),textcoords='offset points',ha='center')
    axes[1].set_xticks(xs,['R6 parent','R7 selected']);axes[1].set_xlim(-.5,1.5);axes[1].set_title('Confirmation: 2048 new matched seeds');axes[1].set_ylabel('Full-run win rate (%)')
    for n,label,color in zip(ns,['R6','R7'],['#677889','#23956f']):
        s=report['evaluation'][n];vals=[s['reach_act2'],s['reach_act3'],s['reach_first'],s['reach_second'],s['wins']];axes[2].plot(range(5),np.array(vals)/2048*100,'o-',label=label,color=color)
    axes[2].set_xticks(range(5),['Act2','Act3','Boss1','Boss2','Win']);axes[2].set_ylabel('Fraction of all 2048 runs (%)');axes[2].set_title('Progression funnel');axes[2].legend()
    fig.savefig(OUT/'results.png',dpi=180);fig.savefig(OUT/'results.pdf');plt.close(fig)
    fig,axes=plt.subplots(3,2,figsize=(13,11),layout='constrained')
    metrics=[('loss_v','Value loss'),('approx_kl','Approximate KL'),('entropy','Combat/action entropy'),('entropy_macro','Macro entropy'),('sps','Accepted decisions/s'),('run_win_rate','Sampled training run win rate')]
    for ax,(metric,title) in zip(axes.flat,metrics):
        for name,rs in logs.items():
            x=np.array([r['total_steps'] for r in rs])/1e6;y=np.array([r[metric] for r in rs]);ax.plot(x[19:],np.convolve(y,np.ones(20)/20,'valid'),label=name)
        ax.set_title(title);ax.set_xlabel('Cumulative accepted decisions (M)');ax.grid(alpha=.2)
    axes[0,0].legend();fig.suptitle('R7 learning curves: 20-update means; training win rates are not evaluation rates')
    fig.savefig(OUT/'learning-curves.png',dpi=160);fig.savefig(OUT/'learning-curves.pdf');plt.close(fig)
    print(json.dumps({k:report[k] for k in ['started_at','ended_at','driver_elapsed_hours','confirmation_paired','stage_paired','descriptive_factor_decomposition_pp','matched_entry_resources']},indent=2))


if __name__=='__main__':main()
