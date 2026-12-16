"""Audit the corrected-engine baseline and report paired development results."""
import argparse
import json
from pathlib import Path
import time

from lab import ROOT, write_json
from long_run import evaluate_result, paired_outcomes, read, sha


def outcomes(job):
    folder=Path(job['out'])
    rows=[json.loads(s) for p in folder.glob('runs_s*.jsonl') for s in p.read_text().splitlines()]
    data={r['seed']:bool(r['win']) for r in rows}
    expected={f"{job['seed_prefix']}{i:04d}" for i in range(job['runs'])}
    if len(rows)!=len(data) or set(data)!=expected:
        raise ValueError('Unexpected seed membership')
    manifest=read(folder/'eval-manifest.json')
    if manifest.get('weights')!='raw' or sha(folder/'checkpoint.pt')!=job['sha256']:
        raise ValueError('Frozen raw checkpoint identity mismatch')
    return data


def baseline():
    plan=read(PLAN)
    parent=plan['arms'][0]
    job={'out':str(ROOT/f'artifacts/eval-{NAME}-baseline'),'runs':plan['baseline_runs'],
         'sha256':parent['parent_sha256'],'version':parent['parent_version'],
         'total_steps':parent['parent_steps'],'seed_prefix':plan['validation_prefix'],
         'engine_sha256':plan['environment_sha256']}
    result=evaluate_result(job)
    data=outcomes(job)
    write_json(Path(job['out'])/'audit.json',{'audit':'passed','time':time.time(),
               'job':job,'result':result,'exact_seed_membership':True,'weights':'raw'})
    return job,result,data


def summarize():
    _,base,parent=baseline()
    out=ROOT/'artifacts'/NAME
    state=read(out/'status.json')
    audit=read(out/'final-audit.json')
    if state['state']!='completed' or audit.get('audit')!='passed':
        raise ValueError('Final audit must pass before a completed result is reported')
    results=[]
    for job in state['evaluations']:
        result=evaluate_result(job)
        data=outcomes(job)
        entry={'arm':job['arm'],'phase':job['phase'],'result':result}
        if job['seed_prefix']==state['validation_prefix']:
            entry['paired_with_parent']=paired_outcomes(data,{s:parent[s] for s in data})
        results.append(entry)
    conf=state['final_confirmation']
    confirmation_jobs=[j for j in state['evaluations'] if j['phase']=='confirmation']
    target=None
    if conf['state']=='completed':
        selected=next(j for j in confirmation_jobs if j['arm']==conf['selected_arm'])
        parent_job=next(j for j in confirmation_jobs if j['arm']=='parent')
        if selected['sha256']!=conf['selected_sha256'] or parent_job['sha256']!=conf['parent_sha256']:
            raise ValueError('Confirmation identity differs from selected frozen pair')
        paired=paired_outcomes(outcomes(selected),outcomes(parent_job))
        if paired!=conf['paired']:
            raise ValueError('Confirmation pairing mismatch')
        threshold=read(PLAN)['targets']['confirmation_win_rate']
        import math
        minimum=math.ceil(threshold*selected['runs'])
        target={'target_rate':threshold,'required_wins':minimum,'one_percent_reached':selected['result']['wins']>=minimum,
                'positive_paired_difference':paired['win_rate_difference']>0,
                'paired_exact_p_below_005':paired['exact_two_sided_p']<.05}
    report={'time':time.time(),'audit':'passed','baseline':base,'evaluations':results,
            'confirmation':conf,'planning_target_checks':target,
            'training':audit['arms'],
            'limitations':['Development sets; not the untouched course acceptance holdout.',
                          'One training seed; optimization strategy superiority is not established.',
                          'No pooling of reused validation seed sets; report raw policy separately from search.']}
    write_json(out/'results.json',report)
    lines=[f'{NAME} development experiment results',f'Generated at Unix time {report["time"]}.',
           f'Corrected-engine parent baseline: {base["wins"]}/{base["runs"]}.','']
    for e in results:
        r=e['result'];lo,hi=r['wilson_95']
        lines.append(f'{e["arm"]}/{e["phase"]}: {r["wins"]}/{r["runs"]}, '
                     f'{r["win_rate"]:.2%}, Wilson 95% [{lo:.2%}, {hi:.2%}].')
    lines.extend(['','Confirmation: '+json.dumps(conf,sort_keys=True),
                  'Planning target checks: '+json.dumps(target),*report['limitations']])
    (out/'results.txt').write_text('\n'.join(lines)+'\n')
    print(json.dumps({'audit':'passed','confirmation':conf,'target_checks':target}),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline-only',action='store_true')
    parser.add_argument('--name',required=True)
    parser.add_argument('--parent-plan',type=Path,required=True)
    args=parser.parse_args()
    NAME=args.name;PLAN=args.parent_plan
    if args.baseline_only:
        print(json.dumps(baseline()[1]),flush=True)
    else:
        summarize()
