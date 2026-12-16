#!/usr/bin/env python3
"""Inspect a saved bridge log and optionally replay inference; never drive a game."""
from __future__ import annotations

import argparse
import base64
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import struct

from policy_service import Policy, SEARCH_SECONDS, validate_frame

IDENTITY_KEYS = ("protocol", "game_version", "game_assembly_sha256", "vocab_sha256", "aliases_sha256", "checkpoint_sha256")


def distribution(values):
    values = sorted(values)
    if not values:
        return {"count": 0}
    return {"count": len(values), "mean": sum(values) / len(values),
            "p95": values[int(.95 * (len(values) - 1))], "max": values[-1]}


def inspect_log(path, *, manifest=None, policy=None):
    events, sources, kinds = Counter(), Counter(), Counter()
    search_results = Counter()
    starts, observations, replies, dispatched = {}, {}, {}, set()
    invalidated = set()
    findings, failures, replay = [], [], []
    latency = {k: [] for k in ("http_round_trip_ms", "inference_ms", "native_task_ms")}

    def issue(line, reason):
        findings.append({"line": line, "reason": reason})

    def timing(line, category, value):
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value < 0:
            issue(line, "invalid " + category)
        else:
            latency[category].append(value)

    with Path(path).open(encoding="utf-8-sig") as log:
        for number, line in enumerate(log, 1):
            try:
                row = json.loads(line)
                session = row.get("session_id", "legacy")
                kind, data = row["kind"], row["data"]
                if not isinstance(session, str) or not isinstance(data, dict) or not isinstance(kind, str):
                    raise ValueError("invalid log record shape")
                events[kind] += 1
                request_id = data.get("request_id", data.get("RequestId"))
                key = (session, request_id)
                if kind == "started":
                    if session in starts:
                        issue(number, "duplicate session start")
                    starts[session] = data
                    missing = [k for k in IDENTITY_KEYS if k not in data]
                    if missing:
                        issue(number, "missing session identities: " + ", ".join(missing))
                    if manifest:
                        expected = manifest.get("model", manifest)
                        for k in IDENTITY_KEYS:
                            if expected.get(k) != data.get(k):
                                issue(number, "manifest/session mismatch: " + k)
                elif kind in ("observation", "non_policy_step"):
                    if type(request_id) is not int or request_id < 0:
                        raise ValueError("invalid observation request ID")
                    raw = base64.b64decode(data["frame_base64"], validate=True)
                    header = validate_frame(raw)
                    if hashlib.sha256(raw).hexdigest() != data["state_id"]:
                        raise ValueError("observation SHA256 mismatch")
                    private_at = 136 + header[2] * (5 + 30) * 4
                    private = struct.unpack_from(f"<{header[2] * 2}f", raw, private_at)
                    if any(x != 0 for x in private):
                        raise ValueError("non-public features in client observation")
                    for i in range(header[2]):
                        if struct.unpack_from("<i", raw, 136 + i * 5 * 4)[0] in (17, 20):
                            raise ValueError("non-public token kind in client observation")
                    if key in observations:
                        raise ValueError("duplicate request ID within session")
                    # A newly requested observation invalidates earlier advice.
                    invalidated.update(k for k in observations if k[0] == session)
                    observations[key] = {**data, "raw": raw, "actions": header[3], "line": number}
                    source = data.get("DecisionSource", "policy" if kind == "observation" else "unknown")
                    sources[source] += 1
                    kinds[data.get("decision_kind", str(header[1]))] += 1
                    if kind == "non_policy_step" and (source not in ("default", "ui") or header[3] != 1):
                        issue(number, "non-policy continuation must be one disclosed default/UI action")
                elif kind == "recommendation":
                    obs = observations.get(key)
                    if obs is None:
                        raise ValueError("recommendation has no recorded observation")
                    if key in invalidated:
                        issue(number, "accepted recommendation follows invalidation")
                    if data["state_id"] != obs["state_id"] or type(data["action"]) is not int or not 0 <= data["action"] < obs["actions"]:
                        raise ValueError("recommendation state/action mismatch")
                    if data.get("checkpoint_sha256") != starts.get(session, {}).get("checkpoint_sha256"):
                        issue(number, "recommendation model differs from session")
                    requested = obs.get("tier", "fast")
                    direct_action = data["action"]
                    if requested == "fast":
                        if data.get("tier") != "fast" or data.get("search_enabled") is not False:
                            issue(number, "unexpected search on direct recommendation")
                    else:
                        search = data["search"]
                        searched = search["reason"] == "searched"
                        direct_action = data["policy_action"]
                        if (requested not in SEARCH_SECONDS or data["requested_tier"] != requested or
                                data["search_enabled"] is not searched or
                                data["tier"] != (requested if searched else "fast") or
                                type(direct_action) is not int or not 0 <= direct_action < obs["actions"] or
                                search["action"] != data["action"] or
                                search["changed"] is not (direct_action != data["action"]) or
                                (not searched and direct_action != data["action"]) or
                                (searched and search["simulations"] <= 0)):
                            issue(number, "search result does not match request, policy or accepted action")
                        search_results[search["reason"]] += 1
                    if key in replies:
                        issue(number, "duplicate accepted recommendation")
                    replies[key] = data
                    if policy:
                        start = starts.get(session, {})
                        if any(start.get(k) != policy.meta.get(k) for k in IDENTITY_KEYS):
                            raise ValueError("replay policy differs from recorded session identities")
                        payload = {k: start[k] for k in IDENTITY_KEYS if k != "checkpoint_sha256"}
                        payload.update(request_id=request_id, state_id=obs["state_id"], frame_base64=obs["frame_base64"], tier="fast")
                        actual = policy.recommend(payload)
                        matched = actual["action"] == direct_action
                        replay.append({"session_id": session, "request_id": request_id, "matched": matched,
                                       "scope": "direct policy before search"})
                        if not matched:
                            issue(number, "frozen policy replay action mismatch")
                elif kind == "dispatch":
                    obs = observations.get(key)
                    if obs is None:
                        raise ValueError("dispatch has no recorded observation")
                    if key in invalidated:
                        issue(number, "dispatch uses invalidated advice")
                    if key in dispatched:
                        issue(number, "duplicate dispatch for one request")
                    dispatched.add(key)
                    if data["state_id"] != obs["state_id"] or type(data["action"]) is not int or not 0 <= data["action"] < obs["actions"]:
                        issue(number, "dispatch state/action mismatch")
                    if data.get("control_id") != obs.get("control_id"):
                        issue(number, "dispatch UI identity differs from captured decision")
                    if data.get("DecisionSource") != obs.get("DecisionSource", "policy"):
                        issue(number, "dispatch source differs from captured decision")
                    if data.get("DecisionSource") == "policy":
                        if key not in replies or replies[key]["action"] != data["action"]:
                            issue(number, "policy dispatch has no matching accepted recommendation")
                    elif data.get("DecisionSource") not in ("default", "ui") or obs["actions"] != 1:
                        issue(number, "undisclosed or ambiguous non-policy dispatch")
                elif kind == "pause" or kind == "capture_status" and data.get("state_id") is None:
                    invalidated.update(k for k in observations if k[0] == session)
                    if kind == "pause":
                        failures.append({"line": number, "kind": kind, "reason": data.get("reason")})
                elif kind == "request_result":
                    timing(number, "http_round_trip_ms", data.get("round_trip_ms"))
                    timing(number, "inference_ms", data.get("inference_ms"))
                elif kind == "settlement":
                    timing(number, "native_task_ms", data.get("Milliseconds"))
                    if data.get("error"):
                        failures.append({"line": number, "kind": kind, "reason": data["error"], "previous_run": data.get("PreviousRun")})
                elif kind in ("capture_error", "execution_error", "request_failed", "stale_response"):
                    failures.append({"line": number, "kind": kind, "detail": data})
            except (ValueError, KeyError, TypeError, AttributeError, struct.error) as exc:
                issue(number, str(exc))
    if not starts:
        issue(0, "no session start/identity record")
    if policy is not None and not replay:
        issue(0, "replay requested but no recorded recommendation was replayed")
    return {"scope": "saved client protocol and dispatch trace; no game execution or live acceptance",
            "trace_consistent": not findings, "sessions": len(starts), "events": dict(events),
            "decision_sources": dict(sources), "decision_kinds": dict(kinds), "findings": findings,
            "search_outcomes": dict(search_results),
            "failure_and_pause_events": failures, "latency_ms": {k: distribution(v) for k, v in latency.items()},
            "latency_limits": "HTTP includes client transit and server work. Native Task duration may include waiting for nested choices; it is not animation completion.",
            "inference_replay": {"requested": policy is not None, "count": len(replay), "results": replay}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--replay-checkpoint", type=Path, help="trusted local frozen checkpoint; replay inference only")
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text()) if args.manifest else None
    policy = Policy(args.replay_checkpoint.resolve()) if args.replay_checkpoint else None
    report = inspect_log(args.log, manifest=manifest, policy=policy)
    with args.out.open("x") as output:
        output.write(json.dumps(report, indent=2) + "\n")
    print(json.dumps({"report": str(args.out), "trace_consistent": report["trace_consistent"], "findings": len(report["findings"])}))
    raise SystemExit(0 if report["trace_consistent"] else 1)


if __name__ == "__main__":
    main()
