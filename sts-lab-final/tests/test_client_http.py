"""Production HTTP routing/error responses over an explicit in-memory transport."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from client_http_memory import request
from policy_service import MAX_BODY


class FakePolicy:
    meta = {"checkpoint_sha256": "frozen", "device": "cpu"}

    def recommend(self, payload):
        if payload == "busy":
            raise BlockingIOError("busy")
        if payload == "bad":
            raise ValueError("bad frame")
        return {"echo": payload}


class HttpHandlerTests(unittest.TestCase):
    def test_health_and_routing(self):
        status, body = request(FakePolicy(), "GET", "/health")
        self.assertEqual((status, body["status"], body["checkpoint_sha256"]), (200, "ready", "frozen"))
        for method in ("GET", "POST"):
            self.assertEqual(request(FakePolicy(), method, "/unknown", {})[0], 404)

    def test_real_parser_passes_json_to_policy(self):
        payload = {"request_id": 7, "label": "测试", "values": [0, 1]}
        self.assertEqual(request(FakePolicy(), "POST", "/recommend", payload), (200, {"echo": payload}))

    def test_busy_and_bad_frame_statuses(self):
        self.assertEqual(request(FakePolicy(), "POST", "/recommend", "busy")[0], 503)
        self.assertEqual(request(FakePolicy(), "POST", "/recommend", "bad")[0], 400)

    def test_browser_origin_rejected(self):
        self.assertEqual(request(FakePolicy(), "POST", "/recommend", {}, headers={"Origin": "https://example.invalid"})[0], 403)

    def test_malformed_json_and_lengths(self):
        for body in (b"{", b"\xff"):
            self.assertEqual(request(FakePolicy(), "POST", "/recommend", body=body)[0], 400)
        for length in ("0", "-1", str(MAX_BODY + 1)):
            self.assertEqual(request(FakePolicy(), "POST", "/recommend", {}, headers={"Content-Length": length})[0], 413)
        self.assertEqual(request(FakePolicy(), "POST", "/recommend", {}, headers={"Content-Length": "NaN"})[0], 400)


if __name__ == "__main__":
    unittest.main()
