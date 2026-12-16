"""Exercise the search comparison entry point with miniature development runs."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from summarize_search import compare


class SearchReport(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.fast, self.balanced, self.deep = [root / tier for tier in ("fast", "balanced", "deep")]
        for folder in (self.fast, self.balanced, self.deep):
            folder.mkdir()
            active = folder != self.fast
            manifest = dict(state="completed", tier=folder.name, device="cpu", weights="ema",
                            checkpoint_sha256="a" * 64, engine_sha256="b" * 64, seeds=["A", "B"],
                            character="IRONCLAD", ascension=10, obs_format=29,
                            settings=dict(simulations=16 if active else 0, budget_ms=1000 if active else 0))
            (folder / "manifest.json").write_text(json.dumps(manifest))
            rows = []
            for seed in manifest["seeds"]:
                win = seed == "A" or active
                rows.append(dict(seed=seed, win=int(win), act=2 if win else 0, steps=4, floor=49 if win else 8,
                                 stuck=0, err=None, fights=[{"act": 2, "room": "Boss"}] * (2 if win else 0),
                                 searches=int(active), changed=0,
                                 macro=dict(searches=int(active), changed=int(active)),
                                 decision_ms=[1, 2, 15, 100], search_ms=[15, 100] if active else [],
                                 timeouts=int(active), fallbacks=int(active)))
            if active:
                rows.reverse()
            (folder / "runs_s0.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))

    def test_cli_matches_by_seed_and_reports_latency(self):
        out = self.fast.parent / "report.json"
        command = [sys.executable, SCRIPTS / "summarize_search.py", self.fast, self.balanced, self.deep,
                   "--out", out]
        stdout = subprocess.check_output(command, text=True)
        doc = json.loads(out.read_text())
        self.assertEqual(json.loads(stdout), doc)
        self.assertEqual(doc["split"], "development")
        baseline = doc["tiers"]["fast"]
        self.assertIsNone(baseline["search_ms"]["p95"])
        self.assertIsNone(baseline["timeouts_per_search"])
        self.assertEqual(baseline["reach_act2"], 1)
        self.assertLess(baseline["wilson_95"][0], .5)
        self.assertGreater(baseline["wilson_95"][1], .5)
        balanced = doc["tiers"]["balanced"]
        self.assertEqual(balanced["reach_final_boss2"], 2)
        self.assertEqual(balanced["decision_ms"]["count"], 8)
        self.assertEqual(balanced["search_ms"]["p95"], 100)
        self.assertEqual(balanced["timeouts_per_search"], .5)
        self.assertEqual(balanced["macro_changed"], 2)
        pair = doc["paired_vs_fast"]["deep"]
        self.assertEqual(pair["candidate_only_wins"], 1)
        self.assertEqual(pair["win_rate_difference"], .5)
        self.assertLess(pair["difference_95"][0], 0)
        self.assertGreater(pair["difference_95"][1], .5)

    def test_invalid_manifests_and_nonmatching_seed_sets(self):
        path = self.balanced / "manifest.json"
        manifest = json.loads(path.read_text())
        for key, replacement in [("weights", "raw"), ("device", "cuda:0"), ("checkpoint_sha256", "c"*64),
                                 ("engine_sha256", "d"*64), ("seeds", ["A", "A"]), ("seeds", ["B"]),
                                 ("state", "running"), ("obs_format", 28), ("ascension", 9)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                path.write_text(json.dumps({**manifest, key: replacement}))
                compare([self.fast, self.balanced])
        rows = self.balanced / "runs_s0.jsonl"
        path.write_text(json.dumps({**manifest, "seeds": ["A", "C"]}))
        rows.write_text(rows.read_text().replace('"B"', '"C"'))
        with self.assertRaisesRegex(ValueError, "seed sets differ"):
            compare([self.fast, self.balanced])

    def test_invalid_outcomes_and_partial_timings(self):
        path = self.balanced / "runs_s0.jsonl"
        row, other = map(json.loads, path.read_text().splitlines())
        for key, replacement in [("err", "crash"), ("stuck", True), ("win", -1), ("seed", "A"),
                                 ("decision_ms", []), ("search_ms", [float("nan"), 1]),
                                 ("timeouts", 3), ("fallbacks", -1), ("changed", 2), ("fights", [])]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                path.write_text(json.dumps({**row, key: replacement}) + "\n" + json.dumps(other))
                compare([self.fast, self.balanced])


if __name__ == "__main__":
    unittest.main()
