"""Install observational PPO target statistics with a preserved source snapshot."""
import difflib
import shutil
import time
from lab import ROOT,RUNTIME,write_json
from long_run import read,sha
from three_gpu import ensure_idle


def main():
    ensure_idle();base=ROOT/'patches/round6';manifest=base/'target-manifest.json'
    if manifest.exists():
        m=read(manifest)
        for p,h in m['after'].items():assert sha(ROOT/p)==h
        print('Target telemetry verified');return
    train=RUNTIME/'python/sts2rl/train.py';before=sha(train)
    assert before==read(ROOT/'artifacts/a10-round5/review.json')['source_hashes_verified'][str(train.relative_to(ROOT))]
    old=train.read_text();needle='            if value_probe:\n                health["value_probe"] = value_probe.observe('
    assert old.count(needle)==1
    insertion='            if os.environ.get("STSLAB_CURRICULUM_AUDIT") == "1":\n                from .target_audit import summarize_targets\n                health["targets"] = summarize_targets(ret, use, data.modes(), macro, cfg.model.hl_min, cfg.model.hl_max)\n'
    new=old.replace(needle,insertion+needle)
    archive=ROOT/'artifacts/round6-target-audit-before';archive.mkdir(exist_ok=False)
    shutil.copy2(train,archive/'train.py');assert sha(archive/'train.py')==before
    (archive/'train.py').chmod(0o444)
    target=RUNTIME/'python/sts2rl/target_audit.py'
    assert not target.exists();shutil.copy2(base/'target_audit.py',target)
    train.write_text(new)
    (base/'target-audit.patch').write_text(''.join(difflib.unified_diff(old.splitlines(True),new.splitlines(True),fromfile='a/python/sts2rl/train.py',tofile='b/python/sts2rl/train.py')))
    write_json(manifest,{'id':'round6-target-audit-v1','time':time.time(),'enable_env':'STSLAB_CURRICULUM_AUDIT=1',
                        'before':{str(train.relative_to(ROOT)):before},'archive':str(archive.relative_to(ROOT)),
                        'after':{str(p.relative_to(ROOT)):sha(p) for p in (train,target)},
                        'scope':'Read-only exact accepted target statistics; no learning computation changed'})
    print(read(manifest))


if __name__=='__main__':main()
