"""Check that unattended evaluation cannot silently accept the wrong evidence."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import long_run


class EvaluationIntegrity(unittest.TestCase):
    def test_shared_parent_experiment_rejects_two_different_models(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parents = [{'name': name, 'parent_checkpoint': str(root / name),
                        'parent_sha256': digest, 'parent_version': 1059, 'parent_steps': 34726992}
                       for name,digest in [('control','first'),('late_boss','different')]]
            plan = root / 'plan.json'
            plan.write_text(json.dumps({'arms':parents,'require_shared_parent':True}))
            args = SimpleNamespace(name='paired',train_hours=5,eval_hours=1,final_runs=256,parent_plan=str(plan))
            infos = [{'sha256': p['parent_sha256'],'version':1059,'total_steps':34726992,'config':{}}
                     for p in parents]
            with patch.object(long_run,'ROOT',root), patch.object(long_run,'require_engine'), \
                 patch.object(long_run,'checkpoint_info',side_effect=infos):
                with self.assertRaisesRegex(ValueError,'identical parent'):
                    long_run.prepare(args)
            self.assertFalse((root/'artifacts/paired').exists())

    def setup_job(self, root):
        job = {'out': str(root), 'sha256': 'frozen', 'runs': 2, 'version': 98,
               'total_steps': 3200000, 'seed_prefix': 'HELDOUT_'}
        (root / 'eval-manifest.json').write_text(json.dumps(
            {'state': 'completed', 'checkpoint_sha256': 'frozen'}))
        rows = [{'seed': f'HELDOUT_{i}', 'asc': 10, 'character': 'IRONCLAD', 'version': 98,
                 'stuck': False, 'win': i == 1, 'floor': 20 + i, 'act': 1} for i in range(2)]
        return job, rows

    def write_rows(self, root, rows):
        (root / 'runs_s0.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in rows))

    def test_completed_manifest_does_not_hide_duplicate_seeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job, rows = self.setup_job(root)
            rows[1]['seed'] = rows[0]['seed']
            self.write_rows(root, rows)
            with self.assertRaisesRegex(ValueError, 'duplicated'):
                long_run.evaluate_result(job)

    def test_rejects_mismatched_checkpoint_and_stuck_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job, rows = self.setup_job(root)
            self.write_rows(root, rows)
            with self.assertRaisesRegex(ValueError, 'mismatch'):
                long_run.evaluate_result({**job, 'sha256': 'different'})
            rows[0]['stuck'] = True
            self.write_rows(root, rows)
            with self.assertRaisesRegex(ValueError, 'stuck'):
                long_run.evaluate_result(job)

    def test_result_uses_complete_independent_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            job, rows = self.setup_job(root)
            self.write_rows(root, rows)
            result = long_run.evaluate_result(job)
            self.assertEqual((result['wins'], result['runs'], result['win_rate']), (1, 2, .5))
            self.assertLess(result['wilson_95'][0], .5)
            self.assertGreater(result['wilson_95'][1], .5)

    def test_confirmation_waits_for_same_phase_pair(self):
        state = {'confirmation_runs': 512, 'evaluations': [
            {'phase': 'step6000000', 'state': 'completed', 'result': {'wins': 1}},
            {'phase': 'step10000000', 'state': 'completed', 'result': {'wins': 0}}]}
        long_run.maybe_confirm(state)
        self.assertNotIn('confirmation_scheduled', state)

    def final_state(self, wins=(1,2)):
        names=['continue','lower_noise']
        return {'name':'test','max_cumulative_steps':200,'confirmation_runs':0,
                'engine_sha256':'engine','confirmation_prefix':'CONF_',
                'confirmation_parent_checkpoint':'parent.pt',
                'post_final_confirmation':{'runs':2,'tie_break_arm':'continue'},
                'final_confirmation':{'state':'waiting_for_final_pair'},
                'arms':[{'name':n,'state':'trained','final_checkpoint':{'total_steps':200},
                         'parent':{'version':1,'total_steps':100,'sha256':'parent'}} for n in names],
                'evaluations':[{'arm':n,'phase':'final','state':'completed','result':{'wins':w},
                                'checkpoint':n+'.pt','version':2,'total_steps':200,'sha256':n}
                               for n,w in zip(names,wins)]}

    def test_final_confirmation_freezes_winner_and_shared_parent(self):
        state=self.final_state()
        long_run.maybe_final_confirm(state)
        self.assertEqual(state['final_confirmation']['selected_arm'],'lower_noise')
        jobs=[j for j in state['evaluations'] if j['phase']=='confirmation']
        self.assertEqual([(j['arm'],j['checkpoint']) for j in jobs],
                         [('lower_noise','lower_noise.pt'),('parent','parent.pt')])
        self.assertTrue(all(j['engine_sha256']=='engine' and j['runs']==2 for j in jobs))
        long_run.maybe_final_confirm(state)
        self.assertEqual(len(state['evaluations']),4)  # no duplicate scheduling

    def test_final_confirmation_tie_zero_and_incomplete_budget(self):
        state=self.final_state((1,1));long_run.maybe_final_confirm(state)
        self.assertEqual(state['final_confirmation']['selected_arm'],'continue')
        state=self.final_state((0,0));long_run.maybe_final_confirm(state)
        self.assertEqual(state['final_confirmation']['state'],'skipped_zero_final_wins')
        self.assertEqual(len(state['evaluations']),2)
        long_run.maybe_final_confirm(state)  # terminal skipped state remains safe on later polls
        state=self.final_state();state['arms'][1]['final_checkpoint']['total_steps']=199
        long_run.maybe_final_confirm(state)
        self.assertEqual(state['final_confirmation']['state'],'skipped_incomplete_training')

    def test_final_confirmation_cannot_use_midpoint_or_unfinished_pair(self):
        state=self.final_state();state['evaluations'][1]['phase']='step150'
        long_run.maybe_final_confirm(state)
        self.assertEqual(state['final_confirmation']['state'],'waiting_for_final_pair')
        state=self.final_state();state['evaluations'][0]['state']='failed'
        long_run.maybe_final_confirm(state)
        self.assertEqual(state['final_confirmation']['state'],'waiting_for_final_pair')

    def test_exact_paired_comparison_and_seed_identity(self):
        a={str(i):True for i in range(10)};b={str(i):False for i in range(10)}
        result=long_run.paired_outcomes(a,b)
        self.assertEqual(result['candidate_only_wins'],10)
        self.assertAlmostEqual(result['exact_two_sided_p'],2/1024)
        self.assertEqual(long_run.paired_outcomes(a,a)['exact_two_sided_p'],1)
        with self.assertRaisesRegex(ValueError,'seed sets'):
            long_run.paired_outcomes(a,{'other':False})

    def test_rejects_evaluation_on_wrong_engine(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);job,rows=self.setup_job(root)
            self.write_rows(root,rows)
            with self.assertRaisesRegex(ValueError,'engine identity'):
                long_run.evaluate_result({**job,'engine_sha256':'fixed-engine'})

    def test_completed_confirmation_uses_exact_frozen_pair(self):
        state=self.final_state()
        long_run.maybe_final_confirm(state)
        with tempfile.TemporaryDirectory() as tmp:
            for j in state['evaluations']:
                if j['phase']!='confirmation':continue
                folder=Path(tmp)/j['arm'];folder.mkdir();j['out']=str(folder);j['state']='completed'
                self.write_rows(folder,[{'seed':f'CONF_{i:04d}','win':j['arm']=='lower_noise' and i==0}
                                        for i in range(2)])
            long_run.maybe_final_confirm(state)
            self.assertEqual(state['final_confirmation']['state'],'completed')
            self.assertEqual(state['final_confirmation']['paired']['candidate_only_wins'],1)
            long_run.maybe_final_confirm(state)  # completed state is also idempotent


if __name__ == '__main__':
    unittest.main()
