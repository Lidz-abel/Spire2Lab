"""Reconcile actor provenance with exact learner-accepted telemetry."""
import argparse
from collections import Counter,defaultdict,deque
import gzip
import hashlib
import json
from pathlib import Path
from lab import ROOT,write_json
from long_run import read


def audit_run(run,final=False):
    run=Path(run);root=run/'curriculum-audit'
    logs=[json.loads(x) for x in (run/'log.jsonl').read_text().splitlines() if x.strip()]
    assert logs,'No learner updates'
    starts={};ended=set();aborted=set();states=set();decks=set();origins=set();sampled=Counter();stages=Counter();pools={}
    actors=[];practice=Counter();wins=Counter();category_samples=defaultdict(Counter);current_pools={};archive_states=set()
    for rank in range(2):
        summary=read(root/f'actor-{rank}-summary.json');assert summary
        if final:assert summary['closed'] and summary['active_episodes']==0
        actors.append(summary)
        for line in (root/f'actor-{rank}.jsonl').read_text().splitlines():
            try:e=json.loads(line)
            except ValueError:
                if final:raise
                continue
            ev=e['event'];gid=(rank,e.get('episode_id'))
            if ev in ('pool_add','snapshot_unpooled'):
                s=e['source'];assert s['seed'].startswith(f'R{rank}_')
                states.add(s['state_id']);decks.add(s['deck_id']);origins.add((rank,s['episode_id']))
                if ev=='pool_add':
                    key=f'{rank}:{e["pool"]}';pools[key]={'size':e['size'],'capacity':e['capacity']}
                    current_pools.setdefault(key,deque(maxlen=e['capacity'])).append(s['state_id'])
            elif ev=='begin':
                assert gid not in starts;starts[gid]=e
                s=e['source']
                if s:
                    assert s['state_id'] in states and (rank,s['episode_id']) in origins
                    sampled[s['state_id']]+=1;category_samples[e['category']][s['state_id']]+=1
                if e['category']=='boss3_chain':assert s,'Chain source missing'
            elif ev=='stage':stages[e['category']+':'+e['stage']]+=1
            elif ev=='end':
                assert gid in starts and gid not in ended;ended.add(gid)
                practice[e['category']]+=1;wins[e['category']]+=int(e['win'])
            elif ev=='aborted':assert gid in starts;aborted.add(gid)
    if final:
        for rank in range(2):
            with gzip.open(root/f'snapshots-{rank}.jsonl.gz','rt') as f:
                local=set()
                for line in f:
                    e=json.loads(line)
                    h=hashlib.sha256(json.dumps(e['snapshot'],sort_keys=True,separators=(',',':')).encode()).hexdigest()
                    assert h==e['state_id'] and h not in local
                    assert e['first_source']['seed'].startswith(f'R{rank}_')
                    local.add(h)
                archive_states.update(local)
        assert archive_states==states
        assert sum(a['ended'].get(k,0) for a in actors for k in a['ended'])==len(ended)
    if final:assert set(starts)==ended|aborted and not ended&aborted
    counts=Counter();unique=set();source_episodes=set();previous=None;accepted_total=0
    for row in logs:
        meta=row['curriculum_audit'];n=meta['accepted_steps']
        if previous is not None:assert row['total_steps']-previous==n
        previous=row['total_steps']
        assert sum(meta['by_category'].values())==n
        path=root/f'accepted-v{row["version"]}.jsonl.gz'
        with gzip.open(path,'rt') as f:
            head=json.loads(next(f));assert head['version']==row['version'] and head['accepted_steps']==n
            local=Counter()
            for line in f:
                e=json.loads(line);gid=(e['rank'],e['episode_id']);assert gid in starts
                assert e['category']==starts[gid]['category'] and e['source']==starts[gid]['source']
                assert 0<e['accepted_steps']<=e['received_steps']
                local[e['category']]+=e['accepted_steps']
                if e['source']:
                    unique.add(e['source']['state_id']);source_episodes.add((e['source']['rank'],e['source']['episode_id']))
            assert dict(local)==meta['by_category']
            counts.update(local);accepted_total+=n
    assert dict(counts)==logs[-1]['curriculum_audit']['cumulative_by_category']
    assert len(unique)==logs[-1]['curriculum_audit']['accepted_unique_states']
    assert len(source_episodes)==logs[-1]['curriculum_audit']['accepted_unique_sources']
    result={'audit':'passed','final':final,'run':str(run),'updates':len(logs),
            'accepted_steps':accepted_total,'accepted_by_category':dict(counts),
            'accepted_chain_fraction':counts['boss3_chain']/accepted_total,
            'accepted_second_fraction':counts['boss3_second']/accepted_total,
            'unique_states':len(states),'unique_decks':len(decks),'unique_source_episodes':len(origins),
            'accepted_unique_states':len(unique),'accepted_unique_sources':len(source_episodes),
            'pool_sizes':pools,'archive_verified':final,
            'current_pool_sampled_unique_fraction':{k:len(set(v)&set(sampled))/max(1,len(set(v))) for k,v in current_pools.items()},
            'sampling_by_category':{k:{'samples':sum(v.values()),'unique_states':len(v),
                 'top10_fraction':sum(n for _,n in v.most_common(10))/max(1,sum(v.values()))} for k,v in category_samples.items()},'sampled_unique_states':len(sampled),
            'top10_sampling_fraction':sum(n for _,n in sampled.most_common(10))/max(1,sum(sampled.values())),
            'stages':dict(stages),'ended':dict(practice),'wins':dict(wins),
            'aborted':len(aborted),'active':len(starts)-len(ended)-len(aborted),'actors':actors}
    if final:assert counts['boss3_chain']>0 and stages['boss3_chain:second']>0
    return result


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--run',required=True);p.add_argument('--final',action='store_true');p.add_argument('--out',required=True)
    a=p.parse_args();r=audit_run(a.run,a.final);write_json(Path(a.out),r);print(json.dumps(r))
