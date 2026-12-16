"""Summarize closed R9 evaluations, training logs and the development Boss crossover."""
import json
import hashlib
from collections import Counter
from pathlib import Path
from statistics import mean

import numpy as np

from lab import ROOT, write_json
from long_run import read
from review_round7 import paired_ci, stage, summarize

OUT = ROOT / "artifacts/round9-review"


def read_rows(job):
    folder = Path(job["out"])
    rows = [json.loads(line) for path in sorted(folder.glob("runs_s*.jsonl"))
            for line in path.read_text().splitlines()]
    seeds = {row["seed"] for row in rows}
    assert seeds == {f"{job['seed_prefix']}{i:04d}" for i in range(job["runs"])}
    assert len(rows) == len(seeds)
    assert all(row["character"] == "IRONCLAD" and row["asc"] == 10 and
               row["version"] == job["version"] and not row["stuck"] for row in rows)
    assert sum(row["win"] for row in rows) == job["result"]["wins"]
    return {row["seed"]: row for row in rows}


def boss_entry_bins(rows):
    hp, potions = {}, {}
    for row in rows:
        bosses = [c for c in row["combats"] if c["act"] == 2 and c["room"] == "Boss"]
        if len(bosses) < 2:
            continue
        last = bosses[1]
        for groups, index in ((hp, min(3, 4 * last["hp"] // last["max_hp"])),
                              (potions, min(2, last["potions"]))):
            count = groups.setdefault(index, {"wins": 0, "entries": 0})
            count["wins"] += int(row["win"])
            count["entries"] += 1
    return {"hp_quartiles": hp, "potions_0_1_2plus": potions}


def contrast(rows, previous):
    return paired_ci({s: r["win"] for s, r in rows.items()}, {s: r["win"] for s, r in previous.items()})


def paired_examples(datasets):
    keys = ("parent-confirmation", "selected-confirmation")
    parent, selected = [datasets[k] for k in keys]
    groups = {"R9_only": [], "R8_only": []}
    for seed, a in parent.items():
        b = selected[seed]
        if a["win"] == b["win"] or min(stage(a), stage(b)) < 2:
            continue
        final = [r["combats"][-1] for r in (a, b)]
        if final[0]["encounter"] == final[1]["encounter"]:
            groups["R9_only" if b["win"] else "R8_only"].append(seed)
    cases = {}
    for outcome, group in groups.items():
        seed = min(group, key=lambda s: hashlib.sha256(s.encode()).digest())
        case = {"seed": seed, "eligible": len(group)}
        for name, key in zip(("R8", "R9"), keys):
            row = datasets[key][seed]
            rel = f"artifacts/eval-a10-round9-3gpu-{key}/A10/replays/v{row['version']}_{seed}.jsonl.gz"
            assert (ROOT / rel).exists()
            case[name] = {"win": row["win"], "entry": row["combats"][-1], "replay": rel}
        cases[outcome] = case
    return cases


def crossover(directory=None, versions=None, expected_seeds=None):
    directory = OUT / "crossover" if directory is None else directory
    versions = {"R8": 3811, "R9": 5032} if versions is None else versions
    cells = {}
    for repeat, sample in enumerate((directory, directory / "repeat-2")):
        for policy in versions:
            data = read(sample / f"{policy}.json")
            assert data["version"] == versions[policy]
            for source in versions:
                selected = [row for row in data["cases"] if row["source"] == source]
                cell = {row["seed"]: row for row in selected}
                assert len(cell) == len(selected)
                cells[repeat, source, policy] = cell
    parent = next(iter(versions))
    seeds = sorted(cells[0, parent, parent])
    if expected_seeds is None:
        assert len(seeds) == 233
    else:
        assert set(seeds) == expected_seeds
    assert all(set(cell) == set(seeds) for cell in cells.values())
    rates = {}
    for src in versions:
        for policy in versions:
            attempts = [cells[i, src, policy] for i in range(2)]
            rates[f"{src}_entry_{policy}_policy"] = {
                "runs": len(seeds) * 2,
                "wins": sum(row["win"] for attempt in attempts for row in attempt.values()),
                "wins_by_reseed": [sum(row["win"] for row in attempt.values()) for attempt in attempts],
                "second_boss_entries": sum(row["reached_second"] for attempt in attempts for row in attempt.values())}
    # Average the two reseeds within original seed before the cluster bootstrap.
    outcomes = np.array([[[[int(cells[i, src, policy][s]["win"]) for policy in versions]
                          for src in versions] for i in range(2)] for s in seeds]).mean(axis=1)
    comparisons = {
        "policy_change_averaged_across_sources": (outcomes[:, :, 1] - outcomes[:, :, 0]).mean(axis=1),
        "entry_change_averaged_across_policies": (outcomes[:, 1, :] - outcomes[:, 0, :]).mean(axis=1),
    }
    indices = np.random.default_rng(909).integers(len(seeds), size=(20000, len(seeds)))
    estimates = {name: {"difference": float(delta.mean()), "seed_bootstrap_95":
                 np.quantile(delta[indices].mean(axis=1), [.025, .975]).tolist()}
                 for name, delta in comparisons.items()}
    return {"cells": rates, "contrasts": estimates, "unique_development_seeds": len(seeds)}


def main():
    run = read(ROOT / "artifacts/a10-round9-3gpu/status.json")
    assert run["state"] == "completed"
    evaluations, datasets = {}, {}
    for job in run["evaluations"]:
        assert job["state"] == "completed"
        rows = read_rows(job)
        datasets[job["label"]] = rows
        metrics = summarize(list(rows.values()))
        kept = ("reach_act2", "reach_act3", "reach_first", "reach_second", "wins",
                "factor_rates", "failure_stage", "death_room_groups", "resources", "boss_encounters")
        evaluations[job["label"]] = {k: metrics[k] for k in kept}
        evaluations[job["label"]].update(job["result"], second_entry_bins=boss_entry_bins(rows.values()))
    selected, parent = (datasets[k] for k in ("selected-confirmation", "parent-confirmation"))
    assert not (set(selected) & set(datasets["block4"]))
    matrix = Counter((stage(parent[k]), stage(selected[k])) for k in selected)
    pair = contrast(selected, parent)
    assert pair["candidate_only_wins"] == run["confirmation"]["paired"]["candidate_only_wins"]
    progression = {}
    for name, criterion in (("act2", lambda r: r["act"] >= 1 or r["win"]),
                            ("act3", lambda r: r["act"] >= 2 or r["win"]),
                            ("first", lambda r: stage(r) >= 1), ("second", lambda r: stage(r) >= 2)):
        progression[name] = paired_ci({k: criterion(r) for k, r in selected.items()},
                                      {k: criterion(r) for k, r in parent.items()})
    training = []
    for arm in run["arms"]:
        folder = Path(arm["run"])
        rows = [json.loads(l) for l in (folder / "log.jsonl").read_text().splitlines()]
        session = read(folder / "monitor-session.json")
        summary = {"block": arm["name"], "updates": len(rows),
                   "training_seconds": session["ended_at"] - session["started_at"],
                   "added_decisions": rows[-1]["total_steps"] - arm["parent"]["total_steps"],
                   "sampled_runs": sum(r["cur"]["run"][0] for r in rows),
                   "sampled_wins": sum(r["cur"]["run"][3] for r in rows)}
        summary.update({k: mean(r[k] for r in rows) for k in ("loss_pi", "loss_v", "approx_kl", "t_collect", "t_learn")})
        summary.update({k: sum(r[k] for r in rows) for k in ("nan_skipped", "stale_steps", "stuck", "dropped")})
        training.append(summary)
    dev = ["baseline", "block1", "block2", "block3", "block4"]
    consecutive = {b: contrast(datasets[b], datasets[a]) for a, b in zip(dev, dev[1:])}
    common = sorted(k for k in datasets["baseline"] if all(datasets[label][k].get("boss3") for label in ("baseline", "block4")))
    entries = {}
    for label in ("baseline", "block4"):
        bosses = [datasets[label][k]["boss3"] for k in common]
        entries[label] = {k: mean(b[k] for b in bosses) for k in ("deck", "potions", "upgrades", "max_hp")}
        entries[label]["hp_fraction"] = mean(b["hp"]/b["max_hp"] for b in bosses)
        entries[label]["relics"] = mean(len(json.loads(b["snap"])["relics"]) for b in bosses)
    report = {"evaluations": evaluations, "paired_confirmation": pair, "paired_reach": progression,
              "development_vs_preceding_block": consecutive,
              "failure_stage_transitions": [[matrix[i, j] for j in range(4)] for i in range(4)],
              "training": training, "development_boss_crossover": crossover(),
              "development_common_entry_resources": entries, "paired_replay_examples": paired_examples(datasets)}
    write_json(OUT / "analysis.json", report)


if __name__ == "__main__":
    main()
