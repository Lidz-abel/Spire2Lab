"""Guard against a formal launch before evidence and provenance are ready."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import run_experiment as runner
import summarize_experiment as summary


class Round5Gates(unittest.TestCase):
    def test_no_prepare_when_preflight_missing(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);p=root/'proposal.json';p.write_text('{}')
            with patch.object(runner,'ROOT',root),patch.object(sys,'argv',['run','--name','r5','--parent-plan',str(p),'--prepare']),patch.object(runner.subprocess,'run') as launch:
                with self.assertRaises(AssertionError):runner.main()
                launch.assert_not_called()
            self.assertFalse((root/'artifacts/r5').exists())

    def test_rejects_changed_runtime_before_prepare(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);p=root/'proposal.json'
            p.write_text(json.dumps({'arms':[{'name':n,'parent_sha256':'parent'} for n in ['a','b']],'environment_sha256':'engine'}))
            pre=root/'artifacts/r5-preflight';pre.mkdir(parents=True)
            (pre/'audit.json').write_text(json.dumps({'state':'passed','engine_sha256':'engine','parent_sha256':'parent',
              'results':[{'name':n,'updates':8,'curriculum':{'archive_verified':True}} for n in ['a','b']], 'source_hashes':{'changed.py':'old'}}))
            base=root/'artifacts/eval-r5-baseline';base.mkdir();(base/'audit.json').write_text(json.dumps({'audit':'passed','job':{'engine_sha256':'engine','sha256':'parent'}}))
            (root/'changed.py').write_text('new')
            with patch.object(runner,'ROOT',root),patch.object(sys,'argv',['run','--name','r5','--parent-plan',str(p),'--prepare']),patch.object(runner.subprocess,'run') as launch:
                with self.assertRaisesRegex(AssertionError,'Runtime changed'):runner.main()
                launch.assert_not_called()

    def test_summary_2048_uses_21_wins_target(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);out=root/'artifacts/r5';out.mkdir(parents=True);p=root/'proposal.json';p.write_text(json.dumps({'targets':{'confirmation_win_rate':.01}}))
            conf={'state':'completed','selected_arm':'b','selected_sha256':'selected','parent_sha256':'parent','paired':{'win_rate_difference':.01,'exact_two_sided_p':.02}}
            jobs=[{'arm':n,'phase':'confirmation','runs':2048,'sha256':h,'seed_prefix':'CONF_','result':{'wins':20,'runs':2048,'win_rate':20/2048,'wilson_95':[.005,.02]}} for n,h in [('b','selected'),('parent','parent')]]
            (out/'status.json').write_text(json.dumps({'state':'completed','evaluations':jobs,'validation_prefix':'VALID_','final_confirmation':conf}))
            (out/'final-audit.json').write_text(json.dumps({'audit':'passed','arms':[]}))
            with patch.object(summary,'ROOT',root),patch.object(summary,'NAME','r5',create=True),patch.object(summary,'PLAN',p,create=True),patch.object(summary,'baseline',return_value=({}, {'wins':0,'runs':512},{})),patch.object(summary,'evaluate_result',side_effect=lambda j:j['result']),patch.object(summary,'outcomes',return_value={}),patch.object(summary,'paired_outcomes',return_value=conf['paired']):
                summary.summarize()
            checks=json.loads((out/'results.json').read_text())['planning_target_checks']
            self.assertEqual(checks['required_wins'],21);self.assertFalse(checks['one_percent_reached'])

if __name__=='__main__':unittest.main()
