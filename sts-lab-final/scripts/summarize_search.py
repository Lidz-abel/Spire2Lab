"""Compare complete, matched Ironclad A10 development runs across search tiers."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
from pathlib import Path
import re
from statistics import NormalDist

from lab import write_json
from long_run import paired_outcomes


IDENTITY = ("checkpoint_sha256", "engine_sha256", "weights", "device", "character",
            "ascension", "obs_format")


def wilson(count, n, confidence=.95):
    z = NormalDist().inv_cdf((1 + confidence) / 2)
    rate = count / n
    center = count + z * z / 2
    radius = z * math.sqrt(count * (1 - rate) + z * z / 4)
    return [max(0, (center - radius) / (n + z * z)), min(1, (center + radius) / (n + z * z))]


def paired(candidate, baseline):
    result = paired_outcomes(candidate, baseline)
    # Bound the two discordant proportions simultaneously, then subtract.
    # Even a pilot with zero discordant outcomes has nonzero uncertainty.
    n = result["runs"]
    gain = wilson(result["candidate_only_wins"], n, .975)
    loss = wilson(result["parent_only_wins"], n, .975)
    result["difference_95"] = [gain[0] - loss[1], gain[1] - loss[0]]
    return result


def latency(values):
    """Nearest-rank percentiles over decisions, including timed-out attempts."""
    if not values:
        return {"count": 0, "p50": None, "p95": None, "max": None}
    values.sort()
    n = len(values)
    return {"count": n, "p50": values[math.ceil(n * .50) - 1],
            "p95": values[math.ceil(n * .95) - 1], "max": values[-1]}


def valid_number(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def read_manifest(directory):
    manifest = json.loads((directory / "manifest.json").read_text())
    if not isinstance(manifest, dict) or manifest.get("state") != "completed":
        raise ValueError(f"{directory}: evaluation is incomplete")
    if (manifest.get("character") != "IRONCLAD" or manifest.get("ascension") != 10
            or manifest.get("obs_format") != 29):
        raise ValueError(f"{directory}: expected Ironclad A10, observation format 29")
    for key in ("checkpoint_sha256", "engine_sha256"):
        if not re.fullmatch("[a-f0-9]{64}", str(manifest.get(key))):
            raise ValueError(f"{directory}: missing or invalid {key}")
    if manifest.get("weights") not in ("raw", "ema") or not manifest.get("device"):
        raise ValueError(f"{directory}: missing weight type or device")
    seeds = manifest.get("seeds")
    if (not isinstance(seeds, list) or not seeds or not all(isinstance(s, str) and s for s in seeds)
            or len(set(seeds)) != len(seeds) or manifest.get("runs", len(seeds)) != len(seeds)):
        raise ValueError(f"{directory}: invalid development seeds")
    tier = manifest.get("tier")
    settings = manifest.get("settings")
    if tier not in ("fast", "balanced", "deep") or not isinstance(settings, dict):
        raise ValueError(f"{directory}: missing search tier or settings")
    for key in ("simulations", "budget_ms"):
        value = settings.get(key)
        if not valid_number(value) or (value == 0) != (tier == "fast"):
            raise ValueError(f"{directory}: invalid {key} for {tier}")
    return manifest


def count(row, key):
    value = row.get(key)
    if type(value) is not int or value < 0:
        raise ValueError(f"invalid {key}")
    return value


def timings(row, key, expected):
    values = row.get(key)
    if not isinstance(values, list) or len(values) != expected or not all(map(valid_number, values)):
        raise ValueError(f"expected {expected} finite, nonnegative timings for {key}")
    return values


def record(row, tier, outcomes, totals, decisions, searches):
    seed = row.get("seed")
    if not isinstance(seed, str) or seed in outcomes:
        raise ValueError("invalid or duplicate seed")
    if row.get("stuck") != 0 or row.get("err") or row.get("win") not in (0, 1):
        raise ValueError("failed, stuck or missing run outcome")
    act = count(row, "act")
    fights = row["fights"]
    if not isinstance(fights, list) or any(count(f, "act") > act for f in fights):
        raise ValueError("invalid fight history")
    final_bosses = sum(f["room"] == "Boss" and f["act"] == 2 for f in fights)
    if act > 2 or final_bosses > 2 or (final_bosses and act != 2) or (row["win"] and final_bosses != 2):
        raise ValueError("inconsistent whole-run progression")
    steps = count(row, "steps")
    combat, macro = count(row, "searches"), count(row["macro"], "searches")
    changes, macro_changes = count(row, "changed"), count(row["macro"], "changed")
    attempts = combat + macro
    timeouts, fallbacks = count(row, "timeouts"), count(row, "fallbacks")
    if (not steps or attempts > steps or (tier == "fast" and attempts)
            or changes > combat or macro_changes > macro or max(timeouts, fallbacks) > attempts):
        raise ValueError("inconsistent search counts")
    decisions.extend(timings(row, "decision_ms", steps))
    searches.extend(timings(row, "search_ms", attempts))
    outcomes[seed] = bool(row["win"])
    totals.update(reach_act2=act >= 1, reach_act3=act == 2,
                  reach_final_boss1=final_bosses >= 1, reach_final_boss2=final_bosses == 2,
                  combat_searches=combat, macro_searches=macro, combat_changed=changes,
                  macro_changed=macro_changes, timeouts=timeouts, fallbacks=fallbacks)


def summarize(directory, manifest):
    outcomes, totals = {}, Counter()
    decisions, searches = [], []
    for path in sorted(directory.glob("runs_s*.jsonl")):
        with path.open() as stream:
            for number, line in enumerate(stream, 1):
                try:
                    record(json.loads(line), manifest["tier"], outcomes, totals, decisions, searches)
                except (ValueError, KeyError, TypeError, AttributeError) as error:
                    raise ValueError(f"{path}:{number}: {error}") from error
    if set(outcomes) != set(manifest["seeds"]):
        raise ValueError(f"{directory}: result seeds differ from manifest")
    n, wins = len(outcomes), sum(outcomes.values())
    attempts = len(searches)
    result = dict(settings=manifest["settings"], runs=n, wins=wins, win_rate=wins / n,
                  wilson_95=wilson(wins, n), **totals, decisions=len(decisions), searches=attempts,
                  decision_ms=latency(decisions), search_ms=latency(searches))
    result["changed"] = totals["combat_changed"] + totals["macro_changed"]
    for key in ("timeouts", "fallbacks", "changed"):
        result[key + "_per_search"] = result[key] / attempts if attempts else None
    return result, outcomes


def compare(directories):
    """Read one fast tier and at least one search tier, paired by exact seed."""
    reports, outcomes = {}, {}
    identity = None
    for folder in directories:
        directory = Path(folder)
        manifest = read_manifest(directory)
        tier = manifest["tier"]
        if tier in reports:
            raise ValueError(f"duplicate tier: {tier}")
        current = {key: manifest[key] for key in IDENTITY}
        if identity is not None and current != identity:
            raise ValueError(f"{directory}: comparison identities differ")
        identity = current
        reports[tier], outcomes[tier] = summarize(directory, manifest)
    if "fast" not in outcomes or len(outcomes) < 2:
        raise ValueError("supply fast and at least one search tier")
    pairs = {name: paired(result, outcomes["fast"]) for name, result in outcomes.items() if name != "fast"}
    return {"split": "development", "identity": identity, "tiers": reports, "paired_vs_fast": pairs,
            "difference_interval": "Bonferroni combination of two 97.5% Wilson discordance intervals",
            "latency_percentiles": "Nearest rank across decisions, in ms"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directories", nargs="+", type=Path)
    parser.add_argument("--out", type=Path, help="Save the development report as JSON")
    args = parser.parse_args()
    try:
        report = compare(args.directories)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.out:
        write_json(args.out, report)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
