"""Semantic coverage checks supplement the frozen Round5 accounting audit."""
from collections import Counter
import json
from pathlib import Path

from audit_curriculum import audit_run as accounting_audit


def check_events(events):
    starts={};stages={};ends=set();observed=Counter();missing=Counter()
    version=None
    for e in events:
        kind=e['event'];gid=e.get('episode_id')
        if kind=='opened':
            version=e.get('audit_version')
            assert version=='round6-curriculum-audit-v2','Requires versioned stage telemetry'
        elif kind=='begin':
            assert gid not in starts
            starts[gid]=e;stages[gid]={}
        elif kind in ('stage','stage_unobserved'):
            assert gid in starts and gid not in ends
            assert e['category']==starts[gid]['category']
            stage=e['stage'];assert stage in ('first','second') and stage not in stages[gid]
            r=e['resources'];key=e['category']+':'+stage
            if kind=='stage':
                assert r['observed'] and r['max_hp']>0 and 0<=r['hp']<=r['max_hp'] and r['potions']>=0
                observed[key]+=1
            else:
                assert not r['observed'] and all(r[k] is None for k in ('hp','max_hp','potions'))
                missing[key]+=1
            stages[gid][stage]=r
        elif kind=='end':
            assert gid in starts and gid not in ends
            assert e['category']==starts[gid]['category'] and e['stages']==stages[gid]
            if e['win'] and e['category'] in ('run','boss3_chain'):
                assert set(e['stages'])=={'first','second'},'Victory missing first/second Boss entry'
            ends.add(gid)
    assert version is not None
    return {'observed':dict(observed),'unobserved':dict(missing),'completed_episodes':len(ends)}


def audit_run(run, final=False):
    result=accounting_audit(run,final)
    if not final:return result  # partial JSONL tails are handled by the accounting audit
    results=[]
    for path in sorted((Path(run)/'curriculum-audit').glob('actor-*.jsonl')):
        with path.open() as f:r=check_events(json.loads(s) for s in f if s.strip())
        summary=json.loads(path.with_name(path.stem+'-summary.json').read_text())
        assert r['observed']==summary['stage_counts']
        assert r['unobserved']==summary['stage_unobserved']
        results.append(r)
    result['stage_semantics']={'state':'passed','actors':results}
    return result
