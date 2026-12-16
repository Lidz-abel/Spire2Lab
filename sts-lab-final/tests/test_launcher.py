"""Guard against version mismatch and accidental checkpoint reuse."""
import argparse
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, MagicMock

spec = importlib.util.spec_from_file_location("lab", Path(__file__).resolve().parents[1] / "scripts/lab.py")
lab = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lab)


class LauncherGuards(unittest.TestCase):
    def test_old_game_is_rejected_even_with_required_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("sts2.dll", "GodotSharp.dll", "0Harmony.dll", "res/localization/completion.json",
                         "res/localization/eng/cards.json", "res/localization/zhs/cards.json"):
                p = root / name
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("{}")
            (root / "release_info.json").write_text(json.dumps({"version": "v0.111.1"}))
            with self.assertRaisesRegex(ValueError, "版本不匹配"):
                lab.require_game({"game_dir": tmp})

    def test_missing_resources_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "release_info.json").write_text(json.dumps({"version": lab.VERSION}))
            with self.assertRaisesRegex(ValueError, "completion.json"):
                lab.require_game({"game_dir": tmp})

    def test_scratch_does_not_touch_existing_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            checkpoint = Path(tmp) / "latest.pt"
            checkpoint.write_bytes(b"existing checkpoint")
            args = argparse.Namespace(profile="smoke", run_dir=tmp, resume=False)
            with self.assertRaisesRegex(ValueError, "从零训练要求空"):
                lab.train(args, {}, {})
            self.assertEqual(checkpoint.read_bytes(), b"existing checkpoint")

    def test_resume_requires_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = argparse.Namespace(profile="smoke", run_dir=tmp, resume=True)
            with self.assertRaisesRegex(ValueError, "已有 latest.pt"):
                lab.train(args, {}, {})

    def test_launch_records_config_and_process_exit_without_running_training(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run"
            args = argparse.Namespace(profile="smoke", run_dir=str(run), resume=False)
            child = MagicMock()
            child.__enter__.return_value = child
            child.pid = 123
            child.wait.return_value = 0
            with patch.object(lab, "require_engine"), patch.object(lab.subprocess, "Popen", return_value=child):
                lab.train(args, {"python": "unused-test-python"}, {})
            session = json.loads((run / "monitor-session.json").read_text())
            self.assertEqual(session["state"], "completed")
            event = json.loads((run / "config-history.jsonl").read_text())
            self.assertFalse(event["resume"])
            self.assertEqual(event["config"]["character"], "IRONCLAD")
            self.assertEqual(len(event["config_sha256"]), 64)

    def test_failed_launch_is_not_reported_as_completed(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run"
            args = argparse.Namespace(profile="smoke", run_dir=str(run), resume=False)
            child = MagicMock(); child.__enter__.return_value = child; child.pid = 123; child.wait.return_value = 7
            with patch.object(lab, "require_engine"), patch.object(lab.subprocess, "Popen", return_value=child):
                with self.assertRaises(lab.subprocess.CalledProcessError):
                    lab.train(args, {"python": "unused-test-python"}, {})
            self.assertEqual(json.loads((run / "monitor-session.json").read_text())["state"], "failed")


if __name__ == "__main__":
    unittest.main()
