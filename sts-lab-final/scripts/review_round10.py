"""Analyze full-run outcomes and paired third-act Boss transplants for R10."""
import json
from collections import Counter
from pathlib import Path
from statistics import mean

from lab import ROOT, write_json
from long_run import read
from review_round7 import paired_ci, stage, summarize
from review_round9 import crossover, read_rows

OUT = ROOT / "artifacts/round10-review"
EXPERIMENT = ROOT / "artifacts/a10-round10-4090"


def snapshot_summary(rows, seeds):
    bosses = [rows[s]["boss3"] for s in sorted(seeds)]
    resources = {k: mean(b[k] for b in bosses) for k in ("hp", "max_hp", "deck", "potions", "upgrades")}
    resources["hp_fraction"] = mean(b["hp"] / b["max_hp"] for b in bosses)
    resources["relics"] = mean(len(json.loads(b["snap"])["relics"]) for b in bosses)
    return resources


def training_decisions(state):
    accepted = Counter()
    for arm in state["arms"]:
        with (Path(arm["run"]) / "log.jsonl").open() as log:
            for row in map(json.loads, log):
                accepted.update({name: counts[2] for name, counts in row["cur"].items()})
    final_steps = state["arms"][-1]["progress"]["total_steps"]
    assert sum(accepted.values()) == final_steps - state["parent"]["total_steps"]
    return dict(accepted)


def main():
    state = read(EXPERIMENT / "status.json")
    assert state["state"] == "completed" and state["selected_label"] == "block3"
    jobs = {j["label"]: j for j in state["evaluations"]}
    development = {"R9": read_rows(jobs["baseline"]), "R10": read_rows(jobs["block3"])}
    confirmation = {"R9": read_rows(jobs["parent-confirmation"]), "R10": read_rows(jobs["selected-confirmation"])}
    assert development["R9"].keys() == development["R10"].keys()
    assert confirmation["R9"].keys() == confirmation["R10"].keys()
    assert set(development["R9"]).isdisjoint(confirmation["R9"])
    eligible = [{s for s, r in rows.items() if r.get("boss3", {}).get("snap")
                 and r["boss3"].get("next_encounter")} for rows in development.values()]
    common = set.intersection(*eligible)
    versions = {p: next(iter(rows.values()))["version"] for p, rows in development.items()}
    assert versions == {"R9": 5032, "R10": 5948}
    full_runs = {}
    for policy, rows in confirmation.items():
        metrics = summarize(list(rows.values()))
        full_runs[policy] = {k: metrics[k] for k in ("runs", "reach_act2", "reach_act3", "reach_first",
                            "reach_second", "wins", "factor_rates", "failure_stage", "boss_encounters", "resources")}
    paired = {}
    events = {"act3": lambda r: r["act"] >= 2 or r["win"], "first_boss": lambda r: stage(r) >= 1,
              "second_boss": lambda r: stage(r) >= 2, "win": lambda r: r["win"]}
    for label, event in events.items():
        old, new = [{s: event(r) for s, r in rows.items()} for rows in confirmation.values()]
        paired[label] = paired_ci(new, old)
    replay = crossover(OUT / "crossover", versions, common)
    replay["entry_resources"] = {p: snapshot_summary(rows, common) for p, rows in development.items()}
    replay["method"] = ("Two combat reseeds per common development seed. From each policy's first Act 3 "
                        "Boss snapshot, play both Boss fights with both greedy policies. Average the two "
                        "reseeds within each original seed for the paired 20,000-resample bootstrap.")
    write_json(OUT / "analysis.json", {"versions": versions, "confirmation_full_runs": full_runs,
               "confirmation_paired": paired, "development_crossover": replay,
               "training_decisions_by_curriculum": training_decisions(state)})


if __name__ == "__main__":
    main()
