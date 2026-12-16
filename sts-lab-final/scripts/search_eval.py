"""Play full Ironclad A10 development runs with bounded inference, one tier per output."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from contextlib import ExitStack
import multiprocessing
import hashlib
import json
from pathlib import Path
import time

import numpy as np

from ironclad_search import BUDGET_MS, PUBLIC_RESET, SIMULATIONS, SKIPPED, SearchSession, configure_runtime
from lab import engine_dll, write_json
from long_run import sha


def play(env, evaluator, search, seed, tier):
    from sts2env.protocol import parse

    start = time.monotonic()
    env._proc.send(dict(PUBLIC_RESET, seed=seed, snapshots=True))
    obs = parse(env._proc.recv())
    history, fights, decision_ms, search_ms, trace = [], [], [], [], []
    counts = Counter()
    while not obs.done and not obs.stuck:
        if not obs.num_actions or len(history) >= 6000:
            raise RuntimeError(f"invalid or stalled game on {seed}, step {len(history)}")
        if obs.extra and obs.extra.get("combat"):
            fight = obs.extra["combat"]
            fights.append(dict(room=fight["room"], act=int(obs.act), floor=int(obs.floor),
                               enc=fight.get("encounter"), hp0=int(obs.hp)))
        t0 = time.monotonic()
        probs = evaluator.policy(obs, mode=1)
        if not np.isfinite(probs).all():
            raise ValueError("nonfinite direct policy")
        greedy = int(probs.argmax())
        action = greedy
        if search is not None:
            choice = search.choose(obs, seed, history, tier, probs, deadline=t0 + BUDGET_MS[tier] / 1000)
            action = choice["action"]
        elapsed = round((time.monotonic() - t0) * 1000, 3)
        decision_ms.append(elapsed)
        if search is not None and choice["reason"] not in SKIPPED:
            search_ms.append(elapsed)
            kind = "combat" if obs.in_combat else "macro"
            counts[kind] += 1
            counts[kind + "_changed"] += int(action != greedy)
            counts["timeouts"] += int(choice["reason"] == "timeout")
            counts["fallbacks"] += int(choice["reason"] != "searched")
            trace.append(dict(step=len(history), floor=obs.floor, kind=obs.decision.name, greedy=greedy,
                              candidates=obs.num_actions, **choice))
        if not 0 <= action < obs.num_actions:
            raise ValueError(f"illegal action at step {len(history)}")
        history.append(action)
        obs = env.step(action)
    actions = json.dumps(history, separators=(",", ":")).encode("ascii")
    return dict(seed=seed, win=int(obs.victory and not obs.stuck), stuck=int(obs.stuck), err=None,
                floor=obs.floor, act=obs.act, steps=len(history), fights=fights,
                searches=counts["combat"], changed=counts["combat_changed"],
                macro=dict(searches=counts["macro"], changed=counts["macro_changed"]),
                timeouts=counts["timeouts"], fallbacks=counts["fallbacks"], search_trace=trace,
                decision_ms=decision_ms, search_ms=search_ms, s=round(time.monotonic() - start, 3),
                actions=history, action_trace_sha256=hashlib.sha256(actions).hexdigest())


def load_policy(args):
    configure_runtime()
    import torch
    from ability_test import load_net
    from sim_pimc import ModelEvaluator

    torch.set_num_threads(args.threads)
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cudnn.allow_tf32 = False
    checkpoint = args.checkpoint.resolve(strict=True)
    model, blob = load_net(str(checkpoint))
    if blob["config"]["character"] != "IRONCLAD" or blob["obs_format"] != 29:
        raise ValueError("requires an Ironclad v29 checkpoint")
    if args.ema and blob.get("weights") != "ema":
        raise ValueError("--ema expects an exported EMA inference checkpoint")
    evaluator = ModelEvaluator(model.to(args.device), device=args.device, strip_priv=True)
    return evaluator, blob


def play_shard(args, index, seeds, identity, evaluator=None):
    checkpoint = args.checkpoint.resolve(strict=True)
    if evaluator is None:
        if sha(checkpoint) != identity:
            raise ValueError("checkpoint changed before shard initialization")
        evaluator, _ = load_policy(args)
    from sts2env.env import Sts2Env

    with ExitStack() as stack:
        engine_log = stack.enter_context((args.out / f"engine_s{index}.log").open("ab"))
        env = stack.enter_context(Sts2Env(engine="csharp", log=engine_log))
        search = None
        if args.tier != "fast":
            search = SearchSession(checkpoint, args.device, args.threads, args.workers,
                                   rooms=args.rooms, acts=args.acts, macro=args.macro, expected_sha256=identity)
            stack.callback(search.close)
        if sha(checkpoint) != identity:
            raise ValueError("checkpoint changed during initialization")
        log = stack.enter_context((args.out / f"runs_s{index}.jsonl").open("x"))
        for seed in seeds:
            result = play(env, evaluator, search, seed, args.tier)
            log.write(json.dumps(result, allow_nan=False) + "\n")
            log.flush()
            print(seed, "win", result["win"], "floor", result["floor"], "searches", len(result["search_ms"]),
                  "fallbacks", result["fallbacks"], "seconds", result["s"], flush=True)
            if result["stuck"]:
                raise RuntimeError(f"engine stuck on {seed}")


def run(args):
    checkpoint = args.checkpoint.resolve(strict=True)
    identity = sha(checkpoint)
    evaluator, blob = load_policy(args)
    if sha(checkpoint) != identity:
        raise ValueError("checkpoint changed during initialization")
    settings = dict(simulations=SIMULATIONS[args.tier], budget_ms=BUDGET_MS[args.tier],
                    rooms=args.rooms, acts=args.acts, macro=args.macro, workers=args.workers,
                    threads=args.threads, jobs=args.jobs, keep_top=True, reseed_rewards=True)
    seeds = [f"STSLAB_SEARCH_DEV_{args.panel}_{i:04d}" for i in range(args.runs)]
    manifest = dict(state="running", split="development", tier=args.tier, device=args.device,
                    character="IRONCLAD", ascension=10, obs_format=29, game_version="v0.114.0",
                    checkpoint=str(checkpoint), checkpoint_sha256=identity, engine_sha256=sha(engine_dll()),
                    version=blob["version"], weights="ema" if blob.get("weights") == "ema" else "raw",
                    settings=settings, seeds=seeds, runs=len(seeds), started_at=time.time())
    args.out.mkdir(parents=True, exist_ok=False)
    path = args.out / "manifest.json"
    write_json(path, manifest)
    try:
        if args.jobs == 1:
            play_shard(args, 0, seeds, identity, evaluator)
        else:
            # Each process owns a policy, a real engine, and its own search
            # workers. Spawn avoids forking Torch after threads have started.
            with ProcessPoolExecutor(args.jobs, mp_context=multiprocessing.get_context("spawn")) as pool:
                shards = [pool.submit(play_shard, args, i, seeds[i::args.jobs], identity)
                          for i in range(args.jobs)]
                for job in shards:
                    job.result()
        manifest["state"] = "completed"
    except BaseException as exc:
        manifest.update(state="failed", error=str(exc))
        raise
    finally:
        manifest.update(ended_at=time.time())
        write_json(path, manifest)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", required=True, type=Path)
    parser.add_argument("--ema", action="store_true", help="Require a pre-exported EMA checkpoint")
    parser.add_argument("--tier", required=True, choices=BUDGET_MS)
    parser.add_argument("--panel", default="001", help="Development seed panel identifier")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--rooms", nargs="+", default=["Boss"], choices=["Boss", "Elite", "Monster"])
    parser.add_argument("--acts", nargs="+", type=int, default=[2], choices=[0, 1, 2],
                        help="Zero-based combat scopes, default is Act 3")
    parser.add_argument("--macro", action="store_true", help="Also search non-combat decisions in all acts")
    parser.add_argument("--jobs", type=int, default=1, help="Independent CPU games in parallel")
    parser.add_argument("--workers", type=int, default=4, help="Simulator workers per search session")
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--device", default="cpu")
    args = parser.parse_args()
    if args.runs < 1 or not args.panel.isalnum() or len(args.panel) > 64:
        parser.error("provide a positive run count and an alphanumeric panel name of up to 64 characters")
    if not 1 <= args.jobs <= args.runs or (args.jobs > 1 and args.device != "cpu"):
        parser.error("use 1 to --runs jobs, with CPU for parallel games")
    if args.threads < 1 or not 1 <= args.workers <= 32:
        parser.error("provide positive threads and 1–32 workers per game")
    run(args)
