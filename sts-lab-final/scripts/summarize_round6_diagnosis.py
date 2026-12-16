"""Verify and summarize the bounded Round6 diagnosis, without training."""
import json
import time
from lab import ROOT, RUNTIME, write_json
from long_run import read, sha
from audit_round6_stages import check_events


def main():
    out=ROOT/'artifacts/round6-diagnosis'
    native_dir=out/'telemetry-confirmed'
    native=read(native_dir/'audit.json');matched=read(out/'matched-bosses/results.json')
    mode=read(out/'matched-bosses/mode-probe/audit.json')
    terminal=read(out/'terminal-rewards.json')
    assert all(r['state']=='passed' for r in (native,matched,mode,terminal))
    for name,n in [('stage-tests.log',6),('three-gpu-tests.log',18)]:
        log=(out/name).read_text();assert f'Ran {n} tests' in log and '\nOK\n' in log
    manifest=read(ROOT/'patches/round6/manifest.json')
    assert sha(ROOT/manifest['runtime_path'])==sha(ROOT/'patches/round6/curriculum_audit.py')==manifest['after_sha256']
    assert sha(ROOT/manifest['native_regression'])==manifest['regression_sha256']
    assert native['patch_sha256']==manifest['after_sha256']
    assert native['checker_sha256']==sha(ROOT/'scripts/check_round6_telemetry.py')
    frozen=ROOT/manifest['frozen_round5_sources'];old=read(frozen/'manifest.json')
    changes=[]
    for path,h in old['files'].items():
        assert sha(frozen/path)==h
        if sha(ROOT/path)!=h:changes.append(path)
    assert changes==[manifest['runtime_path']]
    plan=read(ROOT/'configs/ironclad-round6-plan.json')
    assert sha(plan['parent']['checkpoint'])==plan['parent']['sha256']
    semantics={}
    for path in sorted(native_dir.glob('*/curriculum-audit/actor-0.jsonl')):
        with path.open() as f:semantics[path.parent.parent.name]=check_events(json.loads(s) for s in f if s.strip())
    total=0
    for path in sorted((out/'matched-bosses/tests').glob('*/results.jsonl'))+sorted((out/'matched-bosses/mode-probe').glob('*.jsonl')):
        rows=[json.loads(s) for s in path.read_text().splitlines() if s.strip()]
        assert len(rows)==96 and {r['tag'] for r in rows}==set(range(96)) and not any(r['stuck'] for r in rows)
        total+=len(rows)
    assert total==576
    sources=[ROOT/'scripts'/s for s in ['check_round6_telemetry.py','diagnose_round6_bosses.py',
             'apply_round6_telemetry.py','audit_round6_stages.py','three_gpu.py','summarize_round6_diagnosis.py','check_round6_terminal_rewards.py']]
    report={'state':'passed','time':time.time(),'scope':'Pre-training diagnosis completed; formal training and three-GPU PPO smoke not started',
            'native_replayed_decisions':sum(c['steps'] for c in native['cases']),
            'native_final_regression':str(native_dir.relative_to(ROOT)),
            'matched_policy_rollouts':384,'additional_mode_rollouts':192,'diagnostic_rollouts':total,
            'passed_unit_tests':24,'terminal_reward_checks':terminal,
            'telemetry_patch_installed':manifest,'native_stage_semantics':semantics,
            'frozen_parent_unchanged':True,'archived_r5_sources_verified':True,'current_r5_source_differences':changes,
            'matched_comparison':matched['paired'],'mode_comparison':mode['trials'],
            'source_hashes':{str(p.relative_to(ROOT)):sha(p) for p in sources},
            'remaining':['Actual simultaneous three-GPU eight-update PPO smoke and resource audit',
                         'Fresh parent baseline before formal R6 training',
                         'Full PPO checks on changed C-arm returns, value-target range and batch centering'],
            'limitations':['Native regression is headless execution, not original Windows client verification.',
                           'Same-state diagnostic win rates are not full-run A10 estimates.',
                           'Synthetic terminal-entry edge coverage supplements four native outcome paths.',
                           'No evidence establishes curriculum superiority or a mode-switch fix.']}
    write_json(out/'audit.json',report)
    print(json.dumps({k:report[k] for k in ['state','native_replayed_decisions','diagnostic_rollouts','remaining']}))


if __name__=='__main__':main()
