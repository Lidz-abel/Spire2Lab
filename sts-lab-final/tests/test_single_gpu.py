"""Protect isolation and paired stopping in the bounded single-device driver."""
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import single_gpu as runner


class SingleGPU(unittest.TestCase):
    def test_shared_gpu_capacity(self):
        plan = {'shared_gpu_min_free_mib': 40960}
        with patch.object(runner.subprocess, 'check_output', return_value='GPU-test, Default, 46568'):
            runner.check_gpu_capacity('GPU-test', plan)
        with patch.object(runner.subprocess, 'check_output', return_value='GPU-test, Default, 8192'):
            with self.assertRaises(runner.GpuBusy):
                runner.check_gpu_capacity('GPU-test', plan)
        with patch.object(runner.subprocess, 'check_output', return_value='GPU-test, Exclusive_Process, 46568'):
            with self.assertRaises(ValueError):
                runner.check_gpu_capacity('GPU-test', plan)

    def test_idle_query_is_scoped_to_uuid(self):
        with patch.object(runner.subprocess, 'check_output', side_effect=['GPU-test, 15\n', '']) as query:
            runner.assert_idle('GPU-test')
        for call in query.call_args_list:
            self.assertEqual(call.args[0][1:3], ['-i', 'GPU-test'])

    def test_zero_utilization_does_not_make_existing_process_idle(self):
        with patch.object(runner.subprocess, 'check_output', side_effect=['GPU-test, 15', '123, GPU-test, 2']):
            with self.assertRaises(ValueError):
                runner.assert_idle('GPU-test')

    def test_unknown_memory_and_wrong_uuid_fail_closed(self):
        for value in ('GPU-test, [N/A]', 'GPU-other, 15'):
            with patch.object(runner.subprocess, 'check_output', return_value=value):
                with self.assertRaises(ValueError):
                    runner.assert_idle('GPU-test')

    def test_paired_stop_requires_clear_deterioration(self):
        baseline = {str(i): i < 30 for i in range(512)}
        tied = dict(baseline)
        noisy = dict(baseline, **{'0': False})
        worse = {str(i): False for i in range(512)}
        for candidate, control, expected in [(tied, baseline, False), (noisy, baseline, False),
                                             (worse, baseline, True), (baseline, worse, False)]:
            self.assertEqual(runner.deteriorated(candidate, control), expected)

    def test_incremental_log_handles_partial_and_last_update(self):
        with tempfile.TemporaryDirectory() as directory:
            tail = runner.UpdateLog(directory)
            self.assertFalse(tail.poll())
            path = Path(directory, 'log.jsonl')
            path.write_bytes(b'{"version":1,"nan_skipped":0}\n{"version":')
            self.assertTrue(tail.poll())
            self.assertEqual(tail.latest['version'], 1)
            self.assertFalse(tail.poll())
            with path.open('ab') as stream:
                stream.write(b'2,"nan_skipped":0}\n')
            self.assertTrue(tail.poll(finished=True))
            self.assertEqual(tail.latest['version'], 2)
            with path.open('ab') as stream:
                stream.write(b'{"version":3,"nan_skipped":1}\n')
            with self.assertRaisesRegex(ValueError, 'Nonfinite'):
                tail.poll(finished=True)

    def test_exact_seed_membership_not_just_prefix(self):
        with tempfile.TemporaryDirectory() as directory:
            file = Path(directory) / 'runs_s10.jsonl'
            job = {'out': directory, 'seed_prefix': 'VALID_', 'runs': 2}
            file.write_text('\n'.join(json.dumps({'seed': s, 'win': False}) for s in ('VALID_0000', 'VALID_0001')))
            self.assertEqual(len(runner.outcomes(job)), 2)
            file.write_text('\n'.join(json.dumps({'seed': s, 'win': False}) for s in ('VALID_0000', 'VALID_9999')))
            with self.assertRaises(ValueError):
                runner.outcomes(job)


if __name__ == '__main__':
    unittest.main()
