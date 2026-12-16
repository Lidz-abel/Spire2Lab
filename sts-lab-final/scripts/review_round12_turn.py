"""Exhaust legal continuations of the last recorded turn in two frozen R12 losses."""
from collections import Counter
import gzip
import hashlib
import json
import os
import sys

from lab import ROOT, RUNTIME, engine_dll, write_json

OUT = ROOT / "artifacts/round12-review"


def inspect(path, env, parse, describe, np, vocab, turns=1):
    with gzip.open(path, "rt") as tape:
        header = json.loads(next(tape))
        frames = [json.loads(line) for line in tape]
    last = frames[-1]["g"]
    assert not header["win"] and last[8]
    first_turn = last[7] - turns + 1
    idx = next(i for i, f in enumerate(frames) if f["g"][1] == last[1] and
               f["g"][8] and f["g"][7] == first_turn)
    req = dict(op="reset", mode="run", character="IRONCLAD", ascension=10,
               seed=header["seed"], obs_format=29, loop_cut=True, stall_turns=20,
               snapshots=True, route_summary=True, future_content=True,
               replay=[x["a"] for x in frames[:idx]])
    env._proc.send(req)
    root = parse(env._proc.recv())

    def record(o):
        return describe(o, 0, np.zeros(o.num_actions))

    current = record(root)
    assert all(current[k] == frames[idx][k] for k in ("g", "c", "hand", "pot", "pl", "en"))
    env.snapshot(0)
    actual = []
    for frame in frames[idx:]:
        assert current["g"] == frame["g"] and current["c"] == frame["c"]
        actual.append(frame["a"])
        o = env.step(frame["a"])
        if not o.done:
            current = record(o)
    assert o.done and not o.victory and not o.stuck
    stack = [[]]
    leaves = Counter()
    first_moves = {i: Counter() for i in range(root.num_actions)}
    witness = None
    expanded = 0
    while stack:
        sequence = stack.pop()
        o = env.restore(0, replay=sequence)
        assert not o.stuck
        if o.done:
            outcome = "victory" if o.victory else "death"
        elif not o.in_combat or record(o)["g"][7] > last[7]:
            outcome = "survived_horizon"
        else:
            assert o.num_actions > 0 and len(sequence) < 40 and expanded < 20000
            expanded += 1
            stack.extend(sequence + [i] for i in reversed(range(o.num_actions)))
            continue
        leaves[outcome] += 1
        first_moves[sequence[0]][outcome] += 1
        if outcome != "death" and witness is None:
            witness = {"actions": sequence, "outcome": outcome, "hp": o.hp}
    actions = []
    for i, cand in enumerate(frames[idx]["c"]):
        name = vocab[cand[1][1]] if cand[1] else None
        actions.append({"index": i, "kind": cand[0], "object": name, "leaves": first_moves[i]})
    return dict(seed=header["seed"], version=header["version"], first_turn=first_turn, last_turn=last[7],
                floor=last[1], start_hp=root.hp, start_energy=frames[idx]["g"][5],
                replay_actions_before_root=idx, actual=actual, actual_death_reproduced=True,
                root_actions=actions, expanded=expanded, leaves=leaves, witness=witness)


def main():
    settings = json.loads((ROOT / "artifacts/local-runtime.json").read_text())
    os.environ.update(STSLAB_DOTNET=settings["dotnet"], STS2_GAME_DIR=settings["game_dir"])
    sys.path.insert(0, str(RUNTIME / "python"))
    import numpy as np
    from sts2env.env import Sts2Env
    from sts2env.protocol import parse
    from sts2rl.replay import describe
    digest = hashlib.sha256(engine_dll().read_bytes()).hexdigest()
    experiment = json.loads((ROOT / "artifacts/a10-round12-boss40/status.json").read_text())
    assert digest == experiment["engine_sha256"]
    vocab = (RUNTIME / "engine/catalog/vocab.txt").read_text().splitlines()
    cases = []
    with Sts2Env(dll=engine_dll(), engine="csharp") as env:
        for seed, turns in (("0072", 1), ("0130", 1), ("0072", 2)):
            path = next((OUT / "failure-replays").glob(f"v7475_*_{seed}.jsonl.gz"))
            cases.append(inspect(path, env, parse, describe, np, vocab, turns))
    write_json(OUT / "last-turn-branches.json", {"engine_sha256": digest, "cases": cases})


if __name__ == "__main__":
    main()
