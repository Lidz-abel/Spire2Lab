import base64
import copy
import hashlib
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from analyze_client_session import inspect_log


def fixture():
    labels = json.dumps(["End turn"]).encode()
    raw = struct.pack("<34i", 29, 1, 1, 1, *([0] * 30)) + bytes((5 + 30 + 2 + 5 + 20) * 4) + struct.pack("<i", len(labels)) + labels
    state = hashlib.sha256(raw).hexdigest()
    identities = {"protocol": "stslab-policy-v1", "game_version": "v0.114.0", "checkpoint_sha256": "frozen",
                  "game_assembly_sha256": "game", "vocab_sha256": "vocab", "aliases_sha256": "aliases"}
    def row(kind, **data):
        return {"session_id": "one", "kind": kind, "data": data}
    return [row("started", **identities),
            row("observation", request_id=1, state_id=state, control_id=state + ":ui", DecisionSource="policy", frame_base64=base64.b64encode(raw).decode()),
            row("request_result", request_id=1, round_trip_ms=10, inference_ms=3),
            row("recommendation", request_id=1, state_id=state, action=0, checkpoint_sha256="frozen", tier="fast", search_enabled=False),
            row("dispatch", request_id=1, state_id=state, control_id=state + ":ui", DecisionSource="policy", action=0),
            row("settlement", Id=1, Milliseconds=6, error=None, PreviousRun=False)]


class DiagnosticsTests(unittest.TestCase):
    def inspect(self, rows, **kwargs):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "log.jsonl"
            path.write_text("".join(json.dumps(r) + "\n" for r in rows))
            return inspect_log(path, **kwargs)

    def test_valid_trace_and_separate_latency_boundaries(self):
        report = self.inspect(fixture())
        self.assertTrue(report["trace_consistent"], report["findings"])
        self.assertEqual(report["latency_ms"]["http_round_trip_ms"]["mean"], 10)
        self.assertEqual(report["latency_ms"]["inference_ms"]["mean"], 3)
        self.assertEqual(report["latency_ms"]["native_task_ms"]["mean"], 6)

    def test_duplicate_stale_and_mismatched_dispatch(self):
        duplicate = fixture(); duplicate.append(copy.deepcopy(duplicate[4]))
        stale = fixture(); stale.insert(4, {"session_id": "one", "kind": "pause", "data": {"reason": "input"}})
        mismatch = fixture(); mismatch[4]["data"]["control_id"] = "different screen"
        illegal = fixture(); illegal[4]["data"]["action"] = 1
        for rows in (duplicate, stale, mismatch, illegal):
            with self.subTest(rows=rows):
                self.assertFalse(self.inspect(rows)["trace_consistent"])

    def test_session_scopes_allow_request_counter_restart(self):
        second = fixture()
        for row in second: row["session_id"] = "two"
        self.assertTrue(self.inspect(fixture() + second)["trace_consistent"])

    def test_manifest_and_recorded_model_mismatch(self):
        rows = fixture()
        self.assertFalse(self.inspect(rows, manifest={"model": {}})["trace_consistent"])
        rows[3]["data"]["checkpoint_sha256"] = "new model"
        self.assertFalse(self.inspect(rows)["trace_consistent"])

    def test_corrupt_and_private_observations(self):
        bad_hash = fixture(); bad_hash[1]["data"]["state_id"] = "wrong"
        private = fixture(); data = private[1]["data"]
        wire = bytearray(base64.b64decode(data["frame_base64"]))
        struct.pack_into("<f", wire, 136 + 35 * 4, 1.)
        data.update(state_id=hashlib.sha256(wire).hexdigest(), frame_base64=base64.b64encode(wire).decode())
        for rows in (bad_hash, private):
            self.assertFalse(self.inspect(rows)["trace_consistent"])

    def test_non_policy_steps_remain_disclosed(self):
        rows = fixture(); rows.pop(3); rows.pop(2)
        rows[1]["kind"] = "non_policy_step"
        rows[1]["data"]["DecisionSource"] = "ui"
        rows[2]["data"]["DecisionSource"] = "ui"
        self.assertTrue(self.inspect(rows)["trace_consistent"])
        rows[1]["data"]["DecisionSource"] = "unknown"
        self.assertFalse(self.inspect(rows)["trace_consistent"])

    def test_replay_checks_recorded_action_and_model(self):
        rows = fixture()
        class FakePolicy:
            meta = rows[0]["data"]
            def recommend(self, payload): return {"action": 0}
        report = self.inspect(rows, policy=FakePolicy())
        self.assertTrue(report["trace_consistent"])
        self.assertEqual(report["inference_replay"]["count"], 1)
        class WrongAction(FakePolicy):
            def recommend(self, payload): return {"action": 1}
        self.assertFalse(self.inspect(rows, policy=WrongAction())["trace_consistent"])
        class WrongModel(FakePolicy): meta = {**FakePolicy.meta, "checkpoint_sha256": "wrong"}
        self.assertFalse(self.inspect(rows, policy=WrongModel())["trace_consistent"])

    def test_errors_are_reported_without_claiming_game_success(self):
        rows = fixture(); rows[-1]["data"]["error"] = "native failure"
        report = self.inspect(rows)
        self.assertTrue(report["trace_consistent"])
        self.assertEqual(report["failure_and_pause_events"][0]["reason"], "native failure")
        self.assertNotIn("live_passed", report)

    def test_search_and_fallback_are_recorded_with_their_requested_tier(self):
        rows = fixture()
        rows[1]["data"]["tier"] = "deep"
        result = rows[3]["data"]
        result.update(requested_tier="deep", policy_action=0,
                      search={"reason": "mismatch", "action": 0, "changed": False, "simulations": 0})
        report = self.inspect(rows)
        self.assertTrue(report["trace_consistent"])
        self.assertEqual(report["search_outcomes"], {"mismatch": 1})
        result.update(tier="deep", search_enabled=True)
        result["search"].update(reason="searched", simulations=8)
        self.assertTrue(self.inspect(rows)["trace_consistent"])
        result.update(requested_tier="balanced")
        self.assertFalse(self.inspect(rows)["trace_consistent"])


if __name__ == "__main__": unittest.main()
