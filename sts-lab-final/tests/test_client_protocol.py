import importlib.util
import json
from pathlib import Path
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("client_policy_protocol", ROOT / "scripts/policy_service.py")
protocol = importlib.util.module_from_spec(spec)
spec.loader.exec_module(protocol)


def frame():
    header = [29, 1, 1, 1] + [0] * 30
    labels = json.dumps(["End turn"]).encode()
    return struct.pack("<34i", *header) + bytes((5 + 30 + 2 + 5 + 20) * 4) + struct.pack("<i", len(labels)) + labels


class FrameBoundaryTests(unittest.TestCase):
    def test_accepts_exact_v29_wire_layout(self):
        self.assertEqual(protocol.validate_frame(frame())[:4], (29, 1, 1, 1))

    def test_rejects_all_truncations(self):
        wire = frame()
        for length in range(len(wire)):
            with self.subTest(length=length), self.assertRaises(ValueError):
                protocol.validate_frame(wire[:length])

    def test_rejects_wrong_version_terminal_and_counts(self):
        for offset, value in [(0, 28), (4, 0), (4, 12), (8, -1), (8, 2**30), (12, 0), (16, 1)]:
            wire = bytearray(frame()); struct.pack_into('<i', wire, offset, value)
            with self.subTest(offset=offset, value=value), self.assertRaises(ValueError):
                protocol.validate_frame(wire)

    def test_rejects_unexpected_extra_payload(self):
        with self.assertRaises(ValueError): protocol.validate_frame(frame() + b'\x00\x00\x00\x00')

    def test_rejects_labels_without_matching_candidates(self):
        wire = frame(); labels_at = 136 + (5 + 30 + 2 + 5 + 20) * 4
        for labels in [[], ["one", "two"], {"0": "End turn"}, [5]]:
            text = json.dumps(labels).encode()
            malformed = wire[:labels_at] + struct.pack('<i', len(text)) + text
            with self.subTest(labels=labels), self.assertRaises(ValueError):
                protocol.validate_frame(malformed)


class SearchBoundaryTests(unittest.TestCase):
    def test_public_replay_context(self):
        self.assertIsNone(protocol.search_context({}))
        self.assertIsNone(protocol.search_context({"search_context": {"seed": "TEST"}}))
        context = {"seed": "TEST", "actions": [1, 0]}
        self.assertEqual(protocol.search_context({"search_context": context}), ("TEST", [1, 0]))
        for invalid in ({"rng": 1}, {"actions": [True]}, {"actions": [-1]}, {"actions": [4096]},
                        {"actions": [1] * 6001}, {"seed": ""}, {"seed": "A\nB"}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                protocol.search_context({"search_context": {**context, **invalid}})

    def test_only_legal_on_time_searched_action_can_override_policy(self):
        backend = Mock()
        obs = SimpleNamespace(num_actions=2)
        args = (backend, obs, ("TEST", []), "deep", [0.8, 0.2], 0, 5.0)
        for action, reason, end, expected in [(1, "searched", 4.0, 1), (2, "searched", 2.0, 0),
                                               (1, "mismatch", 2.0, 0), (1, "searched", 5.1, 0)]:
            backend.choose.return_value = {"action": action, "reason": reason, "simulations": 8}
            with patch.object(protocol.time, "monotonic", side_effect=[1.0, end, end]):
                result = protocol.search_decision(*args)
            self.assertEqual(result["action"], expected)
            self.assertEqual(result["changed"], bool(expected))
        with patch.object(protocol.time, "monotonic", return_value=1.0):
            backend.choose.return_value = {"action": 1, "reason": "searched", "simulations": 0}
            result = protocol.search_decision(*args)
            self.assertEqual((result["action"], result["reason"]), (0, "insufficient"))
            backend.choose.side_effect = RuntimeError("engine failed")
            self.assertEqual(protocol.search_decision(*args)["reason"], "error")
            self.assertEqual(protocol.search_decision(backend, obs, None, "deep", [], 0, 5.0)["reason"],
                             "missing_context")


if __name__ == "__main__": unittest.main()
