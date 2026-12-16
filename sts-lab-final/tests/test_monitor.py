import importlib.util
import json
import math
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("monitor", Path(__file__).resolve().parents[1]/"scripts/monitor.py")
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)


class MonitorTests(unittest.TestCase):
    def test_engine_rule_cut_is_visible_even_when_trainer_stuck_is_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); run=root/'runs/a'; run.mkdir(parents=True)
            (run/'log.jsonl').write_text('{"version":1,"stuck":0}\n')
            (run/'engine.log').write_text('[serve] ready\n[stallcut] combat lost\n')
            result=monitor.state(root,'a')
            self.assertEqual(result['engine_stallcuts_window'],1)
            self.assertEqual(result['logs'][0]['stuck'],0)
            self.assertTrue(any('stall_turns' in s for s in result['alerts']))

    def test_practice_total_includes_boss_and_real_slots_not_run(self):
        row = {"combat_episodes": 0, "win_rate": None, "cur": {
            "run": [5, 200, 200, 1, 0], "boss1": [2, 30, 30, 0, 0], "mix_monster": [8, 100, 100, 4, 0]}}
        self.assertEqual(monitor.practice_summary(row), {
            "practice_episodes": 10, "practice_win_rate": .4, "practice_fresh_steps": 130})

    def test_unsupported_gpu_metric_is_missing_not_zero(self):
        self.assertIsNone(monitor.optional_number('[N/A]'))
        self.assertIsNone(monitor.optional_number('NaN'))
        self.assertEqual(monitor.optional_number('49152',1024),48)

    def test_half_written_record_is_not_an_error_and_appears_after_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)/"log.jsonl"
            p.write_text('{"version":1}\n{"version":')
            self.assertEqual(monitor.read_lines(p), ([{"version":1}], 0))
            with p.open('a') as f: f.write('2}\n')
            self.assertEqual(len(monitor.read_lines(p)[0]), 2)

    def test_malformed_complete_line_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"log.jsonl"; p.write_text('broken\n{"version":2}\n')
            self.assertEqual(monitor.read_lines(p), ([{"version":2}], 1))

    def test_nan_is_alerted_and_serialized_as_null_not_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); run=root/'runs'/'a'; run.mkdir(parents=True)
            (run/'log.jsonl').write_text('{"loss_pi":NaN,"version":1,"nan_skipped":2}\n')
            state=monitor.state(root,'a')
            self.assertTrue(any('非有限' in x for x in state['alerts']))
            self.assertIsNone(monitor.clean(state)['logs'][0]['loss_pi'])
            json.dumps(monitor.clean(state),allow_nan=False)

    def test_plan_has_no_fake_training_points(self):
        with tempfile.TemporaryDirectory() as tmp:
            result=monitor.state(Path(tmp),'plan-smoke')
            self.assertEqual(result['logs'],[])
            self.assertEqual(result['state'],'尚未开始训练')

    def test_query_cannot_open_arbitrary_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(KeyError):monitor.state(Path(tmp),'../../etc/passwd')

    def test_evaluation_is_associated_by_run_and_deduplicated_by_seed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); run=root/'runs/a'; folder=root/'artifacts/eval-a';folder.mkdir(parents=True)
            (folder/'eval-manifest.json').write_text(json.dumps({'training_run':str(run.resolve()),'runs':2}))
            rows=[{'seed':'one','version':3,'asc':10,'character':'IRONCLAD','win':True,'floor':50},
                  {'seed':'two','version':3,'asc':10,'character':'IRONCLAD','win':False,'floor':10}]
            (folder/'runs_s0.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows+[rows[0]]))
            result=monitor.evaluations(root,run)
            self.assertEqual(result[0]['runs'],2)
            self.assertEqual(result[0]['win_rate'],.5)
            self.assertEqual(result[0]['floor_mean'],30)
            self.assertEqual(monitor.evaluations(root,root/'runs/b'),[])


if __name__=='__main__':unittest.main()
