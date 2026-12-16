"""Rebuild the R12 loss review from frozen evaluation rows and upstream paper data."""
import argparse
import csv
import gzip
import json
from bisect import bisect_left
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "artifacts/round12-review"
PAPER = ROOT / "references/AlphaDefect-Public"


def rows(role):
    folder = ROOT / f"artifacts/eval-a10-round12-boss40-{role}-confirmation"
    with (folder / "runs_s0.jsonl").open() as f:
        records = [json.loads(line) for line in f]
    result = {r["seed"]: r for r in records}
    assert len(records) == len(result) == 2048
    return result


def bosses(row):
    return [c for c in row["combats"] if c["act"] == 2 and c["room"] == "Boss"]


def finish(row):
    if row["win"]:
        return "win"
    if row["act"] < 2:
        return f"act{row['act'] + 1}"
    count = len(bosses(row))
    return f"boss{count}" if count else "act3_pre_boss"


def rate(entries):
    return {"wins": sum(entries), "runs": len(entries), "rate": mean(entries)}


def panel(records):
    stage = Counter()
    encounters = defaultdict(lambda: [0, 0])
    binned = defaultdict(list)
    resources = defaultdict(list)
    unmatched = []
    for r in records.values():
        stage[finish(r)] += 1
        last = r["combats"][-1]
        attributed = not r["win"] and last["floor"] == r["floor"]
        if not r["win"] and not attributed:
            unmatched.append(r["seed"])
        for i, c in enumerate(r["combats"]):
            label = (c["act"] + 1, c["room"], c["encounter"])
            if c["act"] == 2 and c["room"] == "Boss":
                label += (sum(x["room"] == "Boss" and x["act"] == 2 for x in r["combats"][:i+1]),)
            counter = encounters[label]
            counter[0] += 1
            counter[1] += int(attributed and i == len(r["combats"]) - 1)
        chain = bosses(r)
        if len(chain) == 2:
            c = chain[1]
            pct = c["hp"] / c["max_hp"]
            band = min(3, 4 * c["hp"] // c["max_hp"])
            pot = min(2, c["potions"])
            for group in (f"hp{band}", f"pot{pot}", f"hp{band}_pot{pot}"):
                binned[group].append(r["win"])
            for field in ("deck", "upgrades", "potions", "relics"):
                resources[f"{finish(r)}_{field}"].append(c[field])
            resources[f"{finish(r)}_hp_fraction"].append(pct)
    return {"stages": stage, "second_boss_entry": {k: rate(v) for k, v in sorted(binned.items())},
            "resource_means_second_boss": {k: mean(v) for k, v in resources.items()},
            "encounters": [dict(act=k[0], room=k[1], name=k[2], order=k[3] if len(k)>3 else None,
                                visits=v[0], deaths=v[1]) for k, v in sorted(encounters.items())],
            "unattributed_combat_deaths": sorted(unmatched),
            "stuck": sum(bool(r["stuck"]) for r in records.values())}


def published_losses():
    path = PAPER / "results/losses/losses_ironclad_rv1_greedy.csv"
    with path.open() as f:
        groups = Counter("win" if r["win"] == "1" else r["place"] for r in csv.DictReader(f))
    stages = Counter()
    for k, n in groups.items():
        if k == "win":
            stage = k
        elif k.startswith("Act-3 boss "):
            stage = f"boss{k[-1]}"
        elif k.startswith(("Act-1 ", "Act-2 ")):
            stage = f"act{k[4]}"
        else:
            assert k in {"Act-3 elite", "Act-3 monster"}
            stage = "act3_pre_boss"
        stages[stage] += n
    return {"places": groups, "stages": stages}


def timeline(data):
    ordered = []
    for row in sorted(data):
        while ordered and row[1] > 0 and ordered[-1][1] >= row[1]:
            ordered.pop()
        ordered.append(row)
    return ordered


def paper_curve(targets):
    # Figure 4 removes rolled-back versions, interpolates steps, then smooths 12 evals.
    iron = json.loads((PAPER / "paper/data/curves_v0113_raw.json").read_text())["ironclad"]
    log = timeline(iron["log"])
    steps = {v: s for _, v, s in log}
    versions = sorted(steps)
    evaluations = timeline((r["time"], r["version"], r["win_rate"]) for r in iron["eval"]
                           if r["win_rate"] is not None and r["runs"])
    curve = []
    for _, version, wr in evaluations:
        if not 0 < version <= 24782:
            continue
        if version in steps:
            s = steps[version]
        else:
            i = bisect_left(versions, version)
            a, b = versions[i-1:i+1]
            s = steps[a] + (steps[b] - steps[a]) * (version-a) / (b-a)
        curve.append((s, wr, version))
    result = []
    for target in targets:
        i = min(range(11, len(curve)), key=lambda j: abs(curve[j][0] - target))
        s, wr, version = curve[i]
        result.append(dict(target_steps=target, evaluation_steps=s, version=version, single=wr,
                           trailing_12=mean(x[1] for x in curve[i-11:i+1])))
    return result


def replay_examples(selected, parent):
    vocab = (ROOT / "runtime/alphadefect-v0.114.0/engine/catalog/vocab.txt").read_text().splitlines()
    pairs = []
    # First seed by name meeting each criterion, not an estimate of its frequency.
    for label, parent_win in (("high_hp_regression", True), ("low_hp_both_lost", False)):
        for seed in sorted(selected):
            a, b = selected[seed], parent[seed]
            ba, bb = bosses(a), bosses(b)
            if a["win"] or b["win"] != parent_win or len(ba) != 2 or len(bb) != 2:
                continue
            frac = ba[-1]["hp"] / ba[-1]["max_hp"]
            if (parent_win and frac > .78) or (not parent_win and frac < .15):
                break
        else:
            raise ValueError(f"No example for {label}")
        case = {"label": label, "seed": seed}
        for role, r in (("selected", a), ("parent", b)):
            path = OUT / f"failure-replays/v{r['version']}_{seed}.jsonl.gz"
            with gzip.open(path, "rt") as f:
                header = json.loads(next(f))
                frames = [json.loads(line) for line in f]
            assert header["seed"] == seed and bool(header["win"]) == r["win"]
            fights = []
            for entry in bosses(r):
                states = [x for x in frames if x["g"][1] == entry["floor"] and x["g"][8]]
                assert states and states[0]["g"][2:4] == [entry["hp"], entry["max_hp"]]
                used = []
                for x in states:
                    action = x["c"][x["a"]]
                    if action[0] == 3:
                        used.append({"turn": x["g"][7], "item": vocab[action[1][1]]})
                fights.append(dict(entry=entry, last_observed_turn=states[-1]["g"][7],
                                   last_observed_hp=states[-1]["g"][2], used_potions=used))
            case[role] = {"win": r["win"], "fights": fights}
        pairs.append(case)
    return pairs


def figure(results):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import PercentFormatter

    fig, (left, right) = plt.subplots(1, 2, figsize=(11, 4.6), layout="constrained")
    for label, color, dataset in (("v6864", "#88949c", "parent"), ("v7475", "#167354", "selected"),
                                  ("AlphaDefect, RV1", "#584a9d", "paper_rv1")):
        counts = results[dataset]["stages"]
        n = sum(counts.values())
        second = counts["win"] + counts["boss2"]
        values = [(second + counts["boss1"]) / n, second / n, counts["win"] / n]
        left.plot(range(3), values, marker="o", label=label, color=color, linewidth=2)
    left.set(xticks=range(3), xticklabels=["Enter boss 1", "Enter boss 2", "Win run"],
             title="Share of all runs reaching each milestone")
    left.legend(loc="lower left", frameon=False)
    groups = [results["selected"]["second_boss_entry"][f"hp{i}"] for i in range(4)]
    values = [g["rate"] for g in groups]
    right.bar(range(4), values, color="#167354", width=.65)
    for i, g in enumerate(groups):
        right.text(i, g["rate"] + .025, f"{g['rate']:.1%}\n{g['wins']} / {g['runs']}",
                   ha="center", va="bottom", fontsize=9)
    right.set(xticks=range(4), xticklabels=["<25%", "25–<50%", "50–<75%", "75–100%"],
              xlabel="HP at second-boss entry", title="v7475 win rate after entering boss 2")
    for ax in (left, right):
        ax.set_ylim(0, 1.04)
        ax.yaxis.set_major_formatter(PercentFormatter(1))
        ax.grid(axis="y", alpha=.2)
        ax.set_axisbelow(True)
        ax.spines[["right", "top"]].set_visible(False)
    fig.suptitle("Ironclad A10  |  Local v0.114.0 (2,048 paired seeds) and paper v0.113.1 (1,000 other seeds)",
                 fontsize=12)
    fig.savefig(OUT / "failure-diagnostics.png", dpi=165)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plot", action="store_true", help="Also render the diagnostic figure (matplotlib).")
    args = parser.parse_args()
    selected, parent = rows("selected"), rows("parent")
    assert selected.keys() == parent.keys()
    matrix = Counter((finish(parent[s]), finish(r)) for s, r in selected.items())
    cases = replay_examples(selected, parent)
    results = {"selected": panel(selected), "parent": panel(parent),
               "matched_outcomes": [{"parent": k[0], "selected": k[1], "runs": n}
                                    for k, n in sorted(matrix.items())],
               "paper_rv1": published_losses(),
               "paper_figure4": paper_curve([435405415, 595389154, 750000000]),
               "replay_examples": cases}
    for role in ("selected", "parent"):
        p = results[role]
        deaths = sum(x["deaths"] for x in p["encounters"]) + len(p["unattributed_combat_deaths"])
        assert deaths == 2048 - p["stages"]["win"]
    assert sum(results["paper_rv1"]["stages"].values()) == 1000
    (OUT / "failure-analysis.json").write_text(json.dumps(results, indent=2) + "\n")
    if args.plot:
        figure(results)


if __name__ == "__main__":
    main()
