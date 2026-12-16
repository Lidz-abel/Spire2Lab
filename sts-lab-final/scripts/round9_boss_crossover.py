"""Replay common development Boss entries with both frozen policies on CPU."""
import argparse
import json
import os
import sys
import threading
from pathlib import Path

from lab import ROOT, RUNTIME, write_json
from long_run import read

EXPERIMENTS = {
    9: ("a10-round9-3gpu", {"R8": ("baseline", 3811), "R9": ("block4", 5032)}),
    10: ("a10-round10-4090", {"R9": ("baseline", 5032), "R10": ("block3", 5948)}),
}


def entries(folder):
    snapshots = {}
    for path in folder.glob("runs_s*.jsonl"):
        with path.open() as rows:
            for line in rows:
                row = json.loads(line)
                boss = row.get("boss3")
                if boss and boss.get("snap") and boss.get("next_encounter"):
                    snapshots[row["seed"]] = boss
    return snapshots


def run(label, repeat, round_number):
    settings = read(ROOT / "artifacts/local-runtime.json")
    os.environ.update(STSLAB_DOTNET=settings["dotnet"], STS2_GAME_DIR=settings["game_dir"])
    sys.path.insert(0, str(RUNTIME / "tools"))
    from ability_test import load_net
    from sts2rl.actor import MODE_COMBAT, MODE_RUN
    from sts2rl.evaluator import play
    import torch

    torch.set_num_threads(2)
    experiment, sources = EXPERIMENTS[round_number]
    folders = {name: ROOT / f"artifacts/eval-{experiment}-{job}" for name, (job, _) in sources.items()}
    net, blob = load_net(str(folders[label] / "checkpoint.pt"))
    assert blob["version"] == sources[label][1]
    banks = {name: entries(folder) for name, folder in folders.items()}
    seeds = sorted(set.intersection(*(set(bank) for bank in banks.values())))
    assert seeds
    tasks = []
    for i, seed in enumerate(seeds):
        control, candidate = (banks[name][seed] for name in sources)
        assert all(control[key] == candidate[key] for key in ("encounter", "next_encounter"))
        for name in sources:
            boss = banks[name][seed]
            player = json.loads(boss["snap"])
            assert player["rng"] is None and player["character_id"] == "CHARACTER.IRONCLAD"
            combat_seed = f"STSLAB_R{round_number}_DEV_CROSS_{i:04d}" + ("" if repeat == 1 else f"_R{repeat}")
            spec = dict(character="IRONCLAD", ascension=10, act=2, room="Boss",
                        seed=combat_seed, player_snapshot=boss["snap"],
                        encounter=boss["encounter"], next_encounter=boss["next_encounter"])
            tasks.append(dict(mode="combat", spec=spec, tag=len(tasks), obs_format=29,
                              future_content=True, loop_cut=True, stall_turns=20))
    iterator = iter(tasks)

    def next_task():
        task = next(iterator, None)
        return None if task is None else (task, MODE_COMBAT, "exam")

    out = ROOT / f"artifacts/round{round_number}-review/crossover"
    directory = out if repeat == 1 else out / f"repeat-{repeat}"
    directory.mkdir(parents=True, exist_ok=True)
    results = play(net, "cpu", next_task, 8, threading.Event(), None, {"exam": 3000},
                   str(directory / f"{label}-loops.txt"), blob["version"],
                   policy={"mode_as": MODE_RUN}, time_cap=180)
    assert sorted(row["tag"] for row in results) == list(range(len(tasks)))
    assert not any(row["stuck"] for row in results)
    records = []
    for row in sorted(results, key=lambda r: r["tag"]):
        i = row["tag"]
        records.append(dict(seed=seeds[i // 2], source=list(sources)[i % 2],
                            reached_second=bool(row.get("stage2")), win=bool(row["win"])))
    write_json(directory / f"{label}.json", dict(version=blob["version"], cases=records))
    print(f"{label} completed {len(records)} diagnostic Boss chains", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("policy")
    parser.add_argument("--round", type=int, choices=EXPERIMENTS, default=9)
    parser.add_argument("--repeat", type=int, choices=(1, 2), default=1)
    args = parser.parse_args()
    if args.policy not in EXPERIMENTS[args.round][1]:
        parser.error(f"Unknown policy for round {args.round}: {args.policy}")
    run(args.policy, args.repeat, args.round)
