#!/usr/bin/env python3
"""Loopback-only, read-only inference for the v29 client bridge. No training API."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtime/alphadefect-v0.114.0"
MAX_BODY = 3_000_000
SEARCH_SECONDS = {"balanced": 2.0, "deep": 5.0}


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def validate_frame(raw: bytes):
    """Reject truncated/oversized frames before calling the upstream parser."""
    if len(raw) < 140 or len(raw) > 2_000_000:
        raise ValueError("invalid frame length")
    h = struct.unpack_from("<34i", raw)
    ver, decision, n, m = h[:4]
    if ver != 29 or not 1 <= decision <= 11 or h[4] != 0:
        raise ValueError("expected a nonterminal v29 decision")
    if not 1 <= n <= 8192 or not 1 <= m <= 4096:
        raise ValueError("invalid token or action count")
    end = 136 + n * (5 + 30 + 2) * 4 + m * (5 + 20) * 4
    if len(raw) < end + 4:
        raise ValueError("truncated frame")
    label_len = struct.unpack_from("<i", raw, end)[0]
    if label_len < 0 or end + 4 + label_len != len(raw):
        raise ValueError("invalid labels or unexpected extra/private payload")
    labels = json.loads(raw[end + 4:].decode("utf-8")) if label_len else []
    if not isinstance(labels, list) or len(labels) != m or not all(isinstance(x, str) for x in labels):
        raise ValueError("one label per action is required")
    return h


def search_context(payload):
    """Only the visible run seed and actually played candidate indices may cross the bridge."""
    context = payload.get("search_context")
    if context is None:
        return None
    if not isinstance(context, dict) or context.keys() - {"seed", "actions"}:
        raise ValueError("invalid search context")
    seed, actions = context.get("seed"), context.get("actions")
    if seed is None or actions is None:
        return None
    if not isinstance(seed, str) or len(seed) > 128 or not seed.isprintable() or not seed.strip():
        raise ValueError("invalid public run seed")
    if not isinstance(actions, list) or len(actions) > 6000 or any(
            type(index) is not int or not 0 <= index < 4096 for index in actions):
        raise ValueError("invalid public action history")
    return seed, actions


def search_decision(session, obs, context, tier, probs, greedy_action, deadline):
    """Return the checked search action, or the direct policy at this same state."""
    started = time.monotonic()

    def fallback(reason):
        return {"action": greedy_action, "reason": reason, "simulations": 0, "changed": False,
                "elapsed_ms": round((time.monotonic() - started) * 1000, 3)}

    if context is None:
        return fallback("missing_context")
    if started >= deadline:
        return fallback("timeout")
    seed, history = context
    try:
        result = session.choose(obs, seed, history, tier, probs, deadline=deadline)
        if time.monotonic() > deadline:
            return fallback("timeout")
        action = result["action"]
        if type(action) is not int or not 0 <= action < obs.num_actions:
            return fallback("invalid_action")
        if result["reason"] != "searched":
            action = greedy_action
        elif type(result.get("simulations")) is not int or result["simulations"] <= 0:
            return fallback("insufficient")
        return {**result, "action": action, "changed": action != greedy_action}
    except Exception as exc:
        print(f"Search unavailable ({type(exc).__name__})", file=sys.stderr, flush=True)
        return fallback("error")


class Policy:
    def __init__(self, checkpoint: Path, device="cpu", threads=2, *, enable_search=False, search_workers=4):
        runtime_config = ROOT / "artifacts/local-runtime.json"
        if runtime_config.exists():
            runtime = json.loads(runtime_config.read_text())
            os.environ.setdefault("STSLAB_DOTNET", runtime["dotnet"])
            os.environ.setdefault("STS2_GAME_DIR", runtime["game_dir"])
        else:
            os.environ.setdefault("STSLAB_DOTNET", "dotnet")
        sys.path.insert(0, str(RUNTIME / "python"))
        import numpy as np
        import torch
        from sts2rl.model import ModelConfig, PolicyValueNet, load_state

        self.np, self.torch = np, torch
        torch.set_num_threads(threads)
        self.device = torch.device(device)
        torch.backends.cuda.matmul.allow_tf32 = False
        torch.backends.cudnn.allow_tf32 = False
        # Checkpoint is an operator-supplied, trusted LOCAL file; never accepted over HTTP.
        before = sha256(checkpoint)
        blob = torch.load(checkpoint, map_location="cpu", weights_only=False)
        if sha256(checkpoint) != before:
            raise ValueError("checkpoint changed while loading; use a frozen checkpoint")
        if blob["config"]["character"] != "IRONCLAD":
            raise ValueError("Ironclad checkpoint required")
        self.net = PolicyValueNet(ModelConfig(**blob["config"]["model"])).eval()
        load_state(self.net, blob["state"], blob.get("content_names"))
        if not all(torch.isfinite(t).all().item() for t in self.net.state_dict().values()):
            raise ValueError("non-finite checkpoint")
        self.net.to(self.device)
        self.net.fast = self.device.type == "cuda"
        catalog = RUNTIME / "engine/catalog"
        self.meta = {
            "protocol": "stslab-policy-v1", "game_version": "v0.114.0", "obs_format": 29,
            "character": "IRONCLAD", "mode": "run", "weights": blob.get("weights", "raw"), "tier": "fast",
            "search_enabled": enable_search, "checkpoint_sha256": before,
            "checkpoint_version": blob.get("version"), "device": str(self.device),
            "vocab_sha256": sha256(catalog / "vocab.txt"),
            "aliases_sha256": sha256(catalog / "aliases.txt"),
            "game_assembly_sha256": sha256(ROOT / "private/game/v0.114.0/sts2.dll"),
        }
        self.lock = threading.Lock()
        self.search = None
        if enable_search:
            from ironclad_search import SearchSession
            self.search = SearchSession(checkpoint, device=device, threads=threads,
                                        workers=search_workers, expected_sha256=before)
            self.meta["search_budgets_ms"] = {k: round(v * 1000) for k, v in SEARCH_SECONDS.items()}

    def close(self):
        with self.lock:
            if self.search is not None:
                self.search.close()
                self.search = None

    def recommend(self, payload):
        entered = time.monotonic()
        from sts2env.protocol import parse
        from sts2rl.features import Ragged, collate_ragged

        if not isinstance(payload, dict):
            raise ValueError("JSON object required")
        for key in ("protocol", "game_version", "vocab_sha256", "aliases_sha256", "game_assembly_sha256"):
            if payload.get(key) != self.meta[key]:
                raise ValueError(f"incompatible {key}")
        tier = payload.get("tier", "fast")
        if not isinstance(tier, str) or (tier != "fast" and (tier not in SEARCH_SECONDS or self.search is None)):
            raise ValueError("unavailable inference tier")
        context = search_context(payload) if tier != "fast" else None
        seq = payload.get("request_id")
        if type(seq) is not int or seq < 0:
            raise ValueError("non-negative integer request_id required")
        raw = base64.b64decode(payload["frame_base64"], validate=True)
        validate_frame(raw)
        state_id = hashlib.sha256(raw).hexdigest()
        if payload.get("state_id") != state_id:
            raise ValueError("state hash mismatch")
        obs = parse(raw)
        np = self.np
        if (np.any(obs.tok_priv != 0) or np.any(np.isin(obs.tok_ints[:, 0], [17, 20]))):
            raise ValueError("privileged input is forbidden")
        if not all(np.isfinite(a).all() for a in (obs.tok_feats, obs.cand_feats)):
            raise ValueError("non-finite features")
        vocab_size = self.net.cfg.vocab_size
        for a in (obs.tok_ints[:, 1], obs.tok_ints[:, 4], obs.cand_ints[:, 3]):
            if np.any(a < 0) or np.any(a >= vocab_size):
                raise ValueError("vocabulary index out of bounds")
        if np.any((obs.cand_ints[:, 0] < 1) | (obs.cand_ints[:, 0] > 18)):
            raise ValueError("invalid action kind")
        for refs in (obs.tok_ints[:, 3], obs.cand_ints[:, 1:3]):
            if np.any(refs < -1) or np.any(refs >= len(obs.tok_ints)):
                raise ValueError("entity reference out of bounds")
        if not self.lock.acquire(blocking=False):
            raise BlockingIOError("inference busy; retry with the current state")
        try:
            with self.torch.inference_mode():
                batch = collate_ragged(Ragged.from_obs([obs], np.array([1])),
                                       attend=self.net.cfg.macro_attend).to(self.device)
                logits, _ = self.net(batch)
                row = logits[0, :obs.num_actions].float()
                if not self.torch.isfinite(row).all().item():
                    raise ValueError("non-finite policy output")
                probs = row.softmax(-1).cpu().numpy()
                action = int(row.argmax().item())
            details = {}
            applied = "fast"
            if tier != "fast":
                search = search_decision(self.search, obs, context, tier, probs, action,
                                         entered + SEARCH_SECONDS[tier])
                details = {"policy_action": action, "requested_tier": tier, "search": search}
                if search["reason"] == "searched":
                    applied = tier
                    action = search["action"]
            return {"request_id": seq, "state_id": state_id, "action": action,
                    "label": obs.labels[action], "tier": applied, "search_enabled": applied != "fast", **details,
                    "checkpoint_sha256": self.meta["checkpoint_sha256"],
                    "inference_ms": round((time.monotonic() - entered) * 1000, 3),
                    "alternatives": [{"action": i, "label": obs.labels[i], "policy_probability": float(probs[i])}
                                     for i in sorted(range(len(probs)), key=lambda i: -probs[i])[:3]]}
        finally:
            self.lock.release()


def make_handler(policy):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def reply(self, status, data):
            body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self.reply(200, {"status": "ready", **policy.meta}) if self.path == "/health" else self.reply(404, {"error": "not found"})

        def do_POST(self):
            if self.path != "/recommend":
                return self.reply(404, {"error": "not found"})
            # Browser pages do not need access; the Mod is an HTTP client.
            if self.headers.get("Origin"):
                return self.reply(403, {"error": "browser-origin requests are not supported"})
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if not 0 < n <= MAX_BODY:
                    return self.reply(413, {"error": "invalid request size"})
                self.reply(200, policy.recommend(json.loads(self.rfile.read(n))))
            except BlockingIOError as e:
                self.reply(503, {"error": str(e)})
            except (ValueError, KeyError, TypeError, UnicodeError) as e:
                self.reply(400, {"error": str(e)})
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                pass
            except Exception as e:
                print(f"inference error: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
                self.reply(500, {"error": "inference failed"})

        def log_message(self, fmt, *args):
            pass

    return Handler


def make_server(policy, port=8770):
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(policy))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--checkpoint", type=Path, required=True)
    p.add_argument("--device", default="cpu")
    p.add_argument("--threads", type=int, default=2)
    p.add_argument("--port", type=int, default=8770)
    p.add_argument("--enable-search", action="store_true", help="Allow balanced and deep requests with verified replay context")
    p.add_argument("--search-workers", type=int, default=4)
    args = p.parse_args()
    if not 1 <= args.search_workers <= 32:
        p.error("search-workers must be between 1 and 32")
    policy = Policy(args.checkpoint.resolve(), args.device, args.threads,
                    enable_search=args.enable_search, search_workers=args.search_workers)
    try:
        with make_server(policy, args.port) as server:
            print(json.dumps({"listening": f"http://127.0.0.1:{server.server_port}", **policy.meta}), flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        policy.close()


if __name__ == "__main__":
    main()
