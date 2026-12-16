"""Install tested v2 telemetry, preserving every tracked Round5 source byte."""
import json
import shutil
import time
from lab import ROOT, RUNTIME, engine_dll, write_json
from long_run import sha, read
from three_gpu import ensure_idle


def main():
    ensure_idle()
    patch=ROOT/'patches/round6/curriculum_audit.py'
    target=RUNTIME/'python/sts2rl/curriculum_audit.py'
    manifest=ROOT/'patches/round6/manifest.json'
    if manifest.exists():
        m=read(manifest)
        assert sha(target)==m['after_sha256']==sha(patch)
        print('Installed v2 telemetry verified');return
    proof=ROOT/'artifacts/round6-diagnosis/telemetry/audit.json';r=read(proof)
    assert r['state']=='passed' and r['patch_sha256']==sha(patch)
    assert r['engine_sha256']==sha(engine_dll())
    assert r['actor_sha256']==sha(RUNTIME/'python/sts2rl/actor.py')
    expected=read(ROOT/'artifacts/a10-round5/review.json')['source_hashes_verified']
    for rel,h in expected.items():assert sha(ROOT/rel)==h,rel
    archive=ROOT/'artifacts/round5-frozen-sources-before-round6'
    archive.mkdir(exist_ok=False)
    for rel,h in expected.items():
        dest=archive/rel;dest.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(ROOT/rel,dest);assert sha(dest)==h;dest.chmod(0o444)
    write_json(archive/'manifest.json',{'created_at':time.time(),'reason':'Preserve frozen Round5 provenance before telemetry v2',
                                     'files':expected,'review_sha256':sha(ROOT/'artifacts/a10-round5/review.json')})
    before=sha(target)
    temp=target.with_suffix('.round6.tmp');shutil.copy2(patch,temp);temp.replace(target)
    write_json(manifest,{'id':'round6-curriculum-audit-v2','installed_at':time.time(),
                        'runtime_path':str(target.relative_to(ROOT)),'before_sha256':before,'after_sha256':sha(target),
                        'frozen_round5_sources':str(archive.relative_to(ROOT)),
                        'native_regression':str(proof.relative_to(ROOT)),'regression_sha256':sha(proof),
                        'scope':'Observational stage detection only; no actor, reward, model or native engine changes'})
    print(json.dumps(read(manifest)))


if __name__=='__main__':main()
