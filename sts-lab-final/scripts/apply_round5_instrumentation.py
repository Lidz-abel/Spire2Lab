"""Apply strictly hashed local observation-only curriculum instrumentation."""
import difflib
import json
from pathlib import Path
import shutil

from lab import ROOT,RUNTIME,write_json
from long_run import sha


def replace(text,old,new,count=1):
    if text.count(old)!=count:raise ValueError(f'Unexpected patch site count: {old[:80]}')
    return text.replace(old,new)


def main():
    dest=ROOT/'patches/round5';manifest=dest/'manifest.json'
    if manifest.exists():
        m=json.loads(manifest.read_text())
        for rel,v in m['files'].items():
            if sha(RUNTIME/rel)!=v['after_sha256']:raise ValueError(f'Runtime changed: {rel}')
        if sha(dest/'curriculum_audit.py')!=m['files']['python/sts2rl/curriculum_audit.py']['after_sha256']:
            raise ValueError('Instrumentation module changed after installation')
        print('Existing instrumentation verified');return
    base=ROOT/'artifacts/round5-instrumentation-before';base.mkdir(exist_ok=False)
    files={};patch=[]
    for filename in ['actor.py','curriculum.py','train.py']:
        path=RUNTIME/'python/sts2rl'/filename;old=path.read_text();new=old
        shutil.copy2(path,base/filename)
        if filename=='actor.py':
            new=replace(new,'from .room_log import RoomLog','from .room_log import RoomLog\nfrom .curriculum_audit import CurriculumAudit, metadata as audit_metadata')
            new=replace(new,'"fight0", "nv")','"fight0", "nv", "audit")')
            new=replace(new,'        self.req = None','        self.audit = None\n        self.req = None')
            new=replace(new,'    pools = SnapshotPools(cfg.snapshot_pool)','    pools = SnapshotPools(cfg.snapshot_pool)\n    audit = CurriculumAudit(cfg.run_dir, rank) if os.environ.get("STSLAB_CURRICULUM_AUDIT") == "1" else None')
            for mode,n in [('RUN',1),('COMBAT',2)]:
                needle=f'            trajs[i] = Trajectory(MODE_{mode}, version, spec)'
                new=replace(new,needle,needle+'\n            if audit: audit.begin(trajs[i])',n)
            new=replace(new,'        win = _finish(cfg, t, final, out_queue, rank)','        win = _finish(cfg, t, final, out_queue, rank)\n        if audit: audit.finish(t, final, win)')
            needle='        if t.mode == MODE_RUN and o.extra and "combat" in o.extra:'
            new=replace(new,needle,'        if audit: audit.observe(t, o, potions_held)\n'+needle)
            needle='                    pools.add_probe(o.act, t.snap, t.view)'
            new=replace(new,needle,needle+'\n                    if audit: audit.pool_added(pools, pools.probe[o.act][-1], t, {"floor": int(o.floor)}, probe=True)')
            needle='                ent = pools.add(c, t.snap, t.view, second=second, next_encounter=nxt, prev_encounter=prev)'
            new=replace(new,needle,needle+'\n                if audit: audit.pool_added(pools, ent, t, c)')
            new=replace(new,'    finally:\n        env.close()','    finally:\n        if audit: audit.close()\n        env.close()')
            new=replace(new,'    return {**co, "aux_m": aux_m,','    return {"curriculum_audit": audit_metadata(t, s), **co, "aux_m": aux_m,')
        elif filename=='curriculum.py':
            needle='        if encounter:\n            spec["probe"] = True'
            new=replace(new,needle,'        if "_audit_source" in e:\n            spec["_audit_source"] = e["_audit_source"]\n'+needle)
        else:
            needle='            log.write(json.dumps(rec, ensure_ascii=False) + "\\n"); log.flush()'
            new=replace(new,needle,'            if os.environ.get("STSLAB_CURRICULUM_AUDIT") == "1":\n                from .curriculum_audit import accepted as audit_accepted\n                rec["curriculum_audit"] = audit_accepted(run_dir, version, trajs, use, total_steps)\n'+needle)
        rel=str(path.relative_to(RUNTIME));before=sha(path);path.write_text(new)
        files[rel]={'before_sha256':before,'after_sha256':sha(path)}
        patch.extend(difflib.unified_diff(old.splitlines(True),new.splitlines(True),fromfile='a/'+rel,tofile='b/'+rel))
    target=RUNTIME/'python/sts2rl/curriculum_audit.py';shutil.copy2(dest/'curriculum_audit.py',target)
    files[str(target.relative_to(RUNTIME))]={'before_sha256':None,'after_sha256':sha(target)}
    (dest/'observational.patch').write_text(''.join(patch))
    write_json(manifest,{'id':'round5-curriculum-audit-v1','purpose':'observational metadata only; environment-flag gated',
                         'enable_env':'STSLAB_CURRICULUM_AUDIT=1','files':files,'patch_sha256':sha(dest/'observational.patch')})
    print(json.dumps({'installed':list(files),'manifest':str(manifest)}))


if __name__=='__main__':main()
