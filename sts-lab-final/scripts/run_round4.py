"""Run the prepared bounded experiment, then audit and summarize its outcome."""
import os
import subprocess
import sys
import time

from lab import ROOT, write_json
from long_run import read, sha


def main():
    out=ROOT/'artifacts/a10-round4'
    if (out/'execution.json').exists():
        raise ValueError('Execution already recorded; inspect rather than launch twice')
    preflight=read(ROOT/'artifacts/a10-round4-preflight/audit.json')
    baseline=read(ROOT/'artifacts/eval-a10-round4-baseline/audit.json')
    plan=read(out/'plan.json')
    if preflight.get('state')!='passed' or baseline.get('audit')!='passed':
        raise ValueError('Training preflight and corrected-engine baseline must pass')
    if preflight['engine_sha256']!=plan['engine_sha256'] or baseline['job']['engine_sha256']!=plan['engine_sha256']:
        raise ValueError('Preflight/baseline/plan engine mismatch')
    if any(a['parent']['sha256']!=preflight['parent_sha256'] for a in plan['arms']):
        raise ValueError('Preflight and formal parent differ')
    scripts=['long_run.py','inspect_long_run.py','summarize_round4.py','lab.py','run_round4.py']
    state={'state':'running','started_at':time.time(),'pid':os.getpid(),'stages':[],
           'scripts_sha256':{s:sha(ROOT/'scripts'/s) for s in scripts}}
    write_json(out/'execution.json',state)
    try:
        for name,cmd in [
            ('driver',['scripts/long_run.py','run','--name','a10-round4']),
            ('final-audit',['scripts/inspect_long_run.py','--name','a10-round4','--final']),
            ('summary',['scripts/summarize_round4.py'])]:
            # Refuse a silently edited audit implementation halfway through a long job.
            if any(sha(ROOT/'scripts'/s)!=h for s,h in state['scripts_sha256'].items()):
                raise ValueError('Execution source changed; manual review required')
            stage={'name':name,'started_at':time.time()}
            state['stages'].append(stage);write_json(out/'execution.json',state)
            with (out/f'{name}.console.log').open('w') as log:
                rc=subprocess.call([sys.executable,'-u',*cmd],cwd=ROOT,stdout=log,stderr=subprocess.STDOUT)
            stage.update(returncode=rc,ended_at=time.time())
            write_json(out/'execution.json',state)
            if rc:
                raise RuntimeError(f'{name} failed with exit code {rc}; inspect stage log')
        state.update(state='completed',ended_at=time.time())
        return 0
    except BaseException as e:
        state.update(state='needs_review',error=repr(e),ended_at=time.time())
        raise
    finally:
        write_json(out/'execution.json',state)


if __name__=='__main__':
    raise SystemExit(main())
