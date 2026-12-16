"""Read-only concise progress for the tmux-owned Round6 workflow."""
from datetime import datetime
import json
from pathlib import Path
import statistics
import time
from zoneinfo import ZoneInfo
from lab import ROOT


def read(path):
    try:return json.loads(path.read_text())
    except (OSError,ValueError):return {}


def local(ts):return datetime.fromtimestamp(ts,ZoneInfo('Asia/Shanghai')).isoformat(timespec='seconds') if ts else None


def main():
    now=time.time();workflow=read(ROOT/'artifacts/a10-round6-launch/status.json')
    formal=read(ROOT/'artifacts/a10-round6/status.json')
    state=formal or read(ROOT/'artifacts/a10-round6-smoke/status.json')
    out={'time':local(now),'workflow':workflow.get('state'),'tmux':'sts-a10-round6',
         'experiment':state.get('name'),'experiment_state':state.get('state'),'arms':[],
         'training_deadline':local(state.get('training_deadline')),'evaluation_deadline':local(state.get('evaluation_deadline'))}
    for a in state.get('arms',[]):
        rows=[]
        try:
            for line in (Path(a['run'])/'log.jsonl').read_text().splitlines():
                try:rows.append(json.loads(line))
                except ValueError:pass
        except OSError:pass
        r=rows[-1] if rows else {};parent=a['parent']['total_steps']
        added=r.get('total_steps',parent)-parent
        recent=rows[-10:];rate=statistics.median(x['sps'] for x in recent if x.get('sps',0)>0) if any(x.get('sps',0)>0 for x in recent) else None
        remaining=max(0,a['target_steps']-r.get('total_steps',parent))
        out['arms'].append({'name':a['name'],'state':a['state'],'version':r.get('version'),
            'updates':len(rows),'added_steps':added,'target_added_steps':a['target_steps']-parent,
            'progress':added/max(1,a['target_steps']-parent),'recent_median_sps':rate,
            'estimated_training_end':local(now+remaining/rate) if rate and a['state']=='training' else None,
            'last_update_age_s':round(now-r['time'],1) if r else None,
            'nan_skipped':sum(x.get('nan_skipped',0) for x in rows),'stuck':sum(x.get('stuck',0) for x in rows),
            'stale_steps':sum(x.get('stale_steps',0) for x in rows),
            'latest_targets':r.get('health',{}).get('targets',{}).get('groups',{}).get('all'),
            'run':a['run']})
    out['evaluations']=[{k:j.get(k) for k in ['arm','phase','state','runs','result']} for j in state.get('evaluations',[])]
    baseline=ROOT/'artifacts/eval-a10-round6-baseline'
    out['baseline_completed_runs']=sum(len(p.read_text().splitlines()) for p in baseline.glob('runs_s*.jsonl'))
    print(json.dumps(out,indent=2))


if __name__=='__main__':main()
