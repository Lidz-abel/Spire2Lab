"""Curriculum telemetry v2: native full-run Boss history, explicit missing resources."""
AUDIT_VERSION = "round6-curriculum-audit-v2"
from collections import Counter, deque
import gzip
import hashlib
import json
import os
from pathlib import Path
import time


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def atomic(path,value):
    temp=path.with_suffix('.tmp')
    temp.write_text(json.dumps(value,ensure_ascii=False,allow_nan=False)+'\n')
    temp.replace(path)


def category(t):
    if t.mode==1:return 'run'
    s=t.spec
    if s.get('next_encounter'):return 'boss3_chain'
    if s.get('second'):return 'boss3_second'
    label=s.get('slot') or 'progress'
    if label=='boss':label=f'boss{int(s.get("act",0))+1}'
    return label+('_probe' if s.get('probe') else '')


class CurriculumAudit:
    def __init__(self,run_dir,rank):
        self.root=Path(run_dir)/'curriculum-audit';self.root.mkdir(exist_ok=True)
        self.rank=rank;self.f=(self.root/f'actor-{rank}.jsonl').open('a',buffering=1)
        self.snapshots=gzip.open(self.root/f'snapshots-{rank}.jsonl.gz','at')
        self.states=set();self.decks=set();self.sources=set();self.pools={};self.active={}
        self.samples=Counter();self.sample_states=Counter();self.ends=Counter();self.wins=Counter()
        self.stage_counts=Counter();self.stage_hp=Counter();self.stage_potions=Counter()
        self.stage_unobserved=Counter()
        self.evictions=Counter();self.last_flush=0.;self.closed=False
        self.write('opened',pid=os.getpid(),initial_pools='empty',audit_version=AUDIT_VERSION)

    def write(self,event,**data):
        self.f.write(json.dumps({'event':event,'time':time.time(),'rank':self.rank,**data},ensure_ascii=False,allow_nan=False)+'\n')
        if time.time()-self.last_flush>5:self.flush()

    def flush(self):
        self.f.flush();self.snapshots.flush();self.last_flush=time.time()
        atomic(self.root/f'actor-{self.rank}-summary.json',{
            'time':self.last_flush,'closed':self.closed,'rank':self.rank,
            'unique_states':len(self.states),'unique_decks':len(self.decks),'unique_source_episodes':len(self.sources),
            'pool_sizes':{k:len(v) for k,v in self.pools.items()},'evictions':dict(self.evictions),
            'samples':dict(self.samples),'sampled_unique_states':len(self.sample_states),
            'top_state_samples':self.sample_states.most_common(10),
            'ended':dict(self.ends),'wins':dict(self.wins),'active_episodes':len(self.active),
            'stage_counts':dict(self.stage_counts),'stage_unobserved':dict(self.stage_unobserved),
            'audit_version':AUDIT_VERSION,
            'stage_mean_hp_fraction':{k:self.stage_hp[k]/n for k,n in self.stage_counts.items()},
            'stage_mean_potions':{k:self.stage_potions[k]/n for k,n in self.stage_counts.items()}})

    def begin(self,t):
        source=t.spec.pop('_audit_source',None)
        data={'episode_id':t.gid,'rank':self.rank,'seed':t.spec.get('seed'),'version':t.version,
              'category':category(t),'source':source,'stages':{}}
        t.audit=data;self.active[t.gid]=data
        self.samples[data['category']]+=1
        if source:self.sample_states[source['state_id']]+=1
        self.write('begin',**data)

    def pool_added(self,pools,entry,t,combat,probe=False):
        raw=json.loads(entry['snap']);state_id=digest(raw)
        deck_id=digest(sorted(raw.get('deck',[]),key=lambda c:json.dumps(c,sort_keys=True)))
        source={'episode_id':t.gid,'seed':t.spec['seed'],'version':t.version,'rank':self.rank,
                'act':entry['act'],'floor':combat.get('floor',t.floor),'encounter':entry.get('encounter'),
                'state_id':state_id,'deck_id':deck_id,'second':bool(entry.get('second')),'probe':probe}
        if not source['seed'].startswith(f'R{self.rank}_'):
            raise ValueError('Curriculum audit refuses non-training source seeds')
        entry['_audit_source']=source
        if state_id not in self.states:
            self.snapshots.write(json.dumps({'state_id':state_id,'snapshot':raw,'first_source':source})+'\n')
            self.states.add(state_id)
        self.decks.add(deck_id);self.sources.add(t.gid)
        kind='probe' if probe else combat['room'].lower()
        if kind not in ('probe','boss','monster','elite'):
            self.write('snapshot_unpooled',source=source,room=kind)
            return
        names=[f'{kind}{entry["act"]}']
        actual=getattr(pools,kind)[entry['act']]
        if entry.get('second'):names.append('boss2_second')
        for name in names:
            q=self.pools.setdefault(name,deque(maxlen=actual.maxlen))
            evicted=q[0] if len(q)==q.maxlen else None
            if evicted:self.evictions[name]+=1
            q.append({'state_id':state_id,'episode_id':t.gid})
            self.write('pool_add',pool=name,source=source,evicted=evicted,size=len(q),capacity=q.maxlen)

    def observe(self,t,o,potion_counter):
        if o.stuck:return
        stages=t.audit['stages'];stage=None
        if t.mode==0:
            stage='second' if t.spec.get('second') or (t.spec.get('next_encounter') and int(o.header[23])>=1) else 'first'
        elif o.extra and 'combat' in o.extra:
            c=o.extra['combat']
            if c['room']=='Boss' and int(c['act'])==2:
                # header[23] is only the chained-practice stage. receive() calls
                # us before updating the current fight; completed history is authoritative.
                stage='second' if any(b[0].startswith('2:') for b in t.bosses) else 'first'
        if stage and stage not in stages:
            if o.done or o.num_actions == 0:
                # The native frame proves entry but contains no usable entry resources.
                # Keep it out of HP/potion averages and the legacy dashboard series.
                value={'hp':None,'max_hp':None,'potions':None,'step':len(t.obs),
                       'floor':int(o.floor),'observed':False,'reason':'no_decision_at_entry'}
                stages[stage]=value
                self.stage_unobserved[t.audit['category']+':'+stage]+=1
                self.write('stage_unobserved',episode_id=t.gid,category=t.audit['category'],
                           stage=stage,resources=value)
                return
            potions=potion_counter(o)
            value={'hp':int(o.hp),'max_hp':int(o.max_hp),'potions':int(potions),
                   'step':len(t.obs),'floor':int(o.floor),'observed':True}
            stages[stage]=value
            key=t.audit['category']+':'+stage
            self.stage_counts[key]+=1;self.stage_hp[key]+=value['hp']/max(1,value['max_hp']);self.stage_potions[key]+=potions
            self.write('stage',episode_id=t.gid,category=t.audit['category'],stage=stage,resources=value)

    def finish(self,t,final,win):
        data=t.audit;cat=data['category'];self.ends[cat]+=1;self.wins[cat]+=int(win)
        self.write('end',episode_id=t.gid,category=cat,source=data['source'],
                   stages=data['stages'],win=bool(win),stuck=bool(final.stuck),steps=len(t.obs),
                   final_hp=int(final.hp),final_hp_is_terminal=True)
        self.active.pop(t.gid,None)

    def close(self):
        if self.closed:return
        for data in list(self.active.values()):self.write('aborted',episode_id=data['episode_id'],category=data['category'])
        self.active.clear();self.closed=True;self.write('closed');self.flush()
        self.snapshots.close();self.f.flush();os.fsync(self.f.fileno());self.f.close()


def metadata(t,start):
    if t.audit is None:return None
    return {'episode_id':t.gid,'rank':t.audit['rank'],'category':t.audit['category'],
            'source':t.audit['source'],'seed':t.audit['seed'],'start':start,'stages':dict(t.audit['stages'])}


_accepted_counts=Counter()
_accepted_states=set()
_accepted_sources=set()


def accepted(run_dir,version,trajs,use,total_steps):
    """Describe exact selected indices, after a real update; never modify arrays."""
    selected=set(int(i) for i in use);offset=0;rows=[];counts=Counter()
    for t in trajs:
        meta=t.get('curriculum_audit')
        if meta is None:raise ValueError('Missing curriculum provenance on accepted trajectory')
        n=int(t['len']);used=sum(i in selected for i in range(offset,offset+n));offset+=n
        if not used:continue
        cat=meta['category'];counts[cat]+=used;_accepted_counts[cat]+=used
        source=meta['source']
        if source:_accepted_states.add(source['state_id']);_accepted_sources.add((source['rank'],source['episode_id']))
        rows.append({**meta,'accepted_steps':used,'received_steps':n,'win':t.get('win'),
                     'segment':bool(t.get('segment'))})
    assert sum(counts.values())==len(selected)==len(use)
    root=Path(run_dir)/'curriculum-audit';root.mkdir(exist_ok=True)
    target=root/f'accepted-v{version}.jsonl.gz'
    if target.exists():raise ValueError('Refuse to overwrite accepted-step audit')
    temp=target.with_suffix('.tmp')
    with gzip.open(temp,'wt') as f:
        f.write(json.dumps({'version':version,'total_steps':total_steps,'accepted_steps':len(use)})+'\n')
        for row in rows:f.write(json.dumps(row)+'\n')
    temp.replace(target)
    all_n=sum(_accepted_counts.values())
    result={'accepted_steps':len(use),'by_category':dict(counts),'cumulative_by_category':dict(_accepted_counts),
            'chain_fraction':counts['boss3_chain']/max(1,len(use)),
            'second_fraction':counts['boss3_second']/max(1,len(use)),
            'cumulative_chain_fraction':_accepted_counts['boss3_chain']/max(1,all_n),
            'accepted_unique_states':len(_accepted_states),'accepted_unique_sources':len(_accepted_sources)}
    atomic(root/'accepted-summary.json',{'version':version,'time':time.time(),**result})
    return result
