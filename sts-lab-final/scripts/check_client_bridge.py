#!/usr/bin/env python3
"""Actual native-encoder parity and HTTP inference checks; no game-client claim."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import selectors
import subprocess
import threading
import time
import urllib.error
import urllib.request

from policy_service import Policy, ROOT, make_server, sha256


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--checkpoint", type=Path, default=ROOT / "artifacts/eval-a10-round3-late_boss-final/checkpoint.pt")
    ap.add_argument("--transport", choices=["tcp", "memory"], default="tcp", help="memory exercises HTTP handler without sockets; not network validation")
    ap.add_argument("--seed", default="STSLAB_CLIENT_ENCODER_001")
    ap.add_argument("--tier", choices=("fast", "balanced", "deep"), default="fast")
    ap.add_argument("--full-run", action="store_true", help="continue parity checks to the terminal state or 800 decisions")
    args = ap.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    config = json.loads((ROOT / "artifacts/local-runtime.json").read_text())
    with_search = args.tier != "fast"
    policy = Policy(args.checkpoint.resolve(), enable_search=with_search)
    server = None
    if args.transport == "tcp":
        server = make_server(policy, 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    def exchange(method, path, payload=None):
        if args.transport == "memory":
            from client_http_memory import request
            return request(policy, method, path, payload)
        req = urllib.request.Request(base + path, method=method,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Content-Type": "application/json"})
        try:
            with opener.open(req, timeout=12) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def send(payload):
        status, result = exchange("POST", "/recommend", payload)
        assert status == 200, (status, result)
        return result

    def rejected(payload):
        status, result = exchange("POST", "/recommend", payload)
        assert status == 400, (status, result)

    env = dict(os.environ, STS2_GAME_DIR=config["game_dir"], DOTNET_ROOT=str(Path(config["dotnet"]).parent))
    command = [config["dotnet"], str(ROOT / "probes/ClientEncoderProbe/bin/Release/net9.0/ClientEncoderProbe.dll"), str(ROOT), str(out), args.seed, "full-run" if args.full_run else "short"]
    log = open(out / "engine.log", "w")
    proc = subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log, text=True, bufsize=1)
    selector = selectors.DefaultSelector(); selector.register(proc.stdout, selectors.EVENT_READ)
    timings, decisions, first = [], {}, None
    history, searched = [], []
    replay_target = None
    try:
        status, health = exchange("GET", "/health")
        assert status == 200
        assert health["checkpoint_sha256"] == policy.meta["checkpoint_sha256"]
        start = time.monotonic()
        with open(out / "requests.jsonl", "w") as requests, open(out / "offline-trace.jsonl", "w") as trace:
            def record(kind, data):
                trace.write(json.dumps({"session_id": "offline-encoder-fixture", "source": "headless_fixture_not_live_client", "kind": kind, "data": data}) + "\n")
            record("started", policy.meta)
            while True:
                if not selector.select(45):
                    raise TimeoutError("encoder probe produced no frame within 45 seconds")
                line = proc.stdout.readline()
                if not line: break
                if not line.startswith('{"frame":'): continue
                data = json.loads(line)
                raw = base64.b64decode(data["frame"])
                payload = {k: policy.meta[k] for k in ("protocol", "game_version", "vocab_sha256", "aliases_sha256", "game_assembly_sha256")}
                payload.update(request_id=len(timings), state_id=hashlib.sha256(raw).hexdigest(),
                               frame_base64=data["frame"], tier=args.tier)
                if with_search:
                    payload["search_context"] = {"seed": args.seed, "actions": history.copy()}
                before = time.perf_counter()
                record("observation", {"request_id": payload["request_id"], "state_id": payload["state_id"],
                    "frame_base64": data["frame"], "DecisionSource": "policy", "decision_kind": data["decision"],
                    "tier": args.tier})
                reply = send(payload)
                timings.append((time.perf_counter() - before) * 1000)
                assert reply["state_id"] == payload["state_id"] and reply["request_id"] == payload["request_id"]
                decisions[data["decision"]] = decisions.get(data["decision"], 0) + 1
                # Independent upstream batching/greedy path on the same observation.
                from sts2env.protocol import parse
                from sts2rl.features import Ragged, collate_ragged
                import numpy as np
                with policy.torch.inference_mode():
                    logits, _ = policy.net(collate_ragged(Ragged.from_obs([parse(raw)], np.ones(1, dtype=np.int64)),
                                                        attend=policy.net.cfg.macro_attend).to(policy.device))
                assert reply.get("policy_action", reply["action"]) == int(logits.argmax(-1).item()), "HTTP prior differs from greedy path"
                assert 0 <= reply["action"] < logits.shape[-1]
                if reply["search_enabled"]:
                    assert reply["tier"] == args.tier and reply["search"]["simulations"] > 0
                    searched.append(reply)
                    if replay_target is None and history:
                        replay_target = payload
                if first is None: first = payload
                requests.write(json.dumps({"decision": data["decision"], **reply}) + "\n")
                record("recommendation", reply)
                proc.stdin.write(str(reply["action"]) + "\n"); proc.stdin.flush()
                history.append(reply["action"])
                if time.monotonic() - start > (1800 if with_search else 300):
                    raise TimeoutError("bridge probe exceeded its time budget")
        if proc.wait(timeout=10) != 0:
            raise RuntimeError("encoder probe failed; inspect engine.log")
        audit = json.loads((out / "encoder-audit.json").read_text())
        assert audit["passed"]
        from analyze_client_session import inspect_log
        replay_audit = inspect_log(out / "offline-trace.jsonl", policy=policy)
        (out / "trace-replay-audit.json").write_text(json.dumps(replay_audit, indent=2) + "\n")
        assert replay_audit["trace_consistent"], replay_audit["findings"]
        negative = []
        for key, value in [("state_id", "wrong"), ("vocab_sha256", "wrong"), ("aliases_sha256", "wrong"),
                           ("game_assembly_sha256", "wrong"), ("tier", "unknown" if with_search else "deep"),
                           ("request_id", -1), ("frame_base64", "bad!")]:
            rejected({**first, key: value}); negative.append(key)
        if with_search:
            assert searched, "the probe did not exercise a search"
            fallback = send({k: v for k, v in first.items() if k != "search_context"})
            assert fallback["tier"] == "fast" and fallback["search"]["reason"] == "missing_context"
            rejected({**first, "search_context": {"seed": args.seed, "actions": [], "rng": 123}})
            negative.extend(["missing_context_fallback", "private_search_context"])
            if replay_target is not None:
                mismatch = send({**replay_target, "search_context": {"seed": args.seed, "actions": []}})
                assert mismatch["search"]["reason"] == "mismatch" and mismatch["tier"] == "fast"
                assert mismatch["action"] == mismatch["policy_action"]
                negative.append("incomplete_replay_fallback")
        raw = bytearray(base64.b64decode(first["frame_base64"]))
        import struct
        n = struct.unpack_from('<i', raw, 8)[0]
        struct.pack_into('<f', raw, 136 + n * (5 + 30) * 4, 1.)
        rejected({**first, "frame_base64": base64.b64encode(raw).decode(), "state_id": hashlib.sha256(raw).hexdigest()})
        negative.append("privileged_features")
        sorted_ms = sorted(timings)
        result = {"passed": True, "scope": "native encoder parity plus HTTP policy handler; Windows client remains untested",
                  "transport": args.transport, "network_validated": args.transport == "tcp",
                  "encoder": audit, "http_requests": len(timings), "decisions": decisions,
                  "tier": args.tier, "search_outcomes": replay_audit["search_outcomes"],
                  "search_changed": sum(r["search"]["changed"] for r in searched),
                  "saved_frame_replays": replay_audit["inference_replay"]["count"],
                  "negative_checks": negative, "latency_ms": {"mean": sum(timings)/len(timings), "p95": sorted_ms[int(.95*(len(timings)-1))], "max": max(timings)},
                  "model": policy.meta, "mod_sha256": sha256(ROOT / "client/StsLabMod/bin/Release/net9.0/StsLabMod.dll")}
        (out / "audit.json").write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps(result, indent=2))
    finally:
        if proc.poll() is None:
            proc.kill(); proc.wait()
        selector.close(); log.close()
        if server is not None:
            server.shutdown(); server.server_close()
        policy.close()


if __name__ == "__main__": main()
