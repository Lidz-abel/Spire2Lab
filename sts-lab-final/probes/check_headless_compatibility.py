"""Real engine/protocol/inference checks. No optimizer, backward pass or training."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
settings = json.loads((ROOT / "artifacts/local-runtime.json").read_text())
os.environ["STSLAB_DOTNET"] = settings["dotnet"]
os.environ["DOTNET_ROOT"] = str(Path(settings["dotnet"]).parent)
os.environ["STS2_GAME_DIR"] = settings["game_dir"]
sys.path.insert(0, str(ROOT / "runtime/alphadefect-v0.114.0/python"))

import numpy as np
import torch
from sts2env.env import VecEnv
from sts2rl.catalog import Catalog
from sts2rl.config import TrainConfig
from sts2rl.curriculum import CombatCurriculum, CurriculumConfig, SnapshotPools
from sts2rl.features import Ragged, collate_ragged
from sts2rl.model import PolicyValueNet

FIELDS = ("header", "tok_ints", "tok_feats", "tok_priv", "cand_ints", "cand_feats")


def digest(obs):
    h = hashlib.sha256()
    for key in FIELDS:
        h.update(getattr(obs, key).tobytes())
    return h.hexdigest()


def main():
    started = time.monotonic()
    torch.set_num_threads(2)
    torch.manual_seed(911)
    cfg = TrainConfig.from_args(["--config", str(ROOT / "configs/ironclad-smoke.json")])
    net = PolicyValueNet(cfg.model).eval().to(cfg.actor_device)
    before = {n: p._version for n, p in net.named_parameters()}
    cur = CombatCurriculum(Catalog(), CurriculumConfig.for_character("IRONCLAD"), seed=911)
    pools = SnapshotPools(8)
    flags = {"obs_format": 29, "privileged": True, "future_content": True,
             "route_summary": True, **cfg.cut_flags()}
    requests = [dict(mode="run", character="IRONCLAD", ascension=10, seed=f"COMPAT_RUN_{i}",
                     snapshots=True, **flags) for i in range(2)]
    for act in range(3):
        for enc in ("regular", "elite", "boss"):
            spec = cur.sample(0.7, boss_fraction=0.0)
            spec.update(act=act, encounter=enc, seed=f"COMPAT_COMBAT_{act}_{enc}")
            requests.append(dict(mode="combat", spec=spec, **flags))
    report = {"game_version": "v0.114.0", "obs_format": 29, "episodes": [],
              "paired_frames_compared": 0, "gpu_inference_rows": 0,
              "decision_counts": {}, "snapshot_restore": None, "snapshot_practice": False,
              "ppo_updates": 0, "model_weights_updated": False, "status": "running"}
    counters = Counter()
    out = ROOT / "artifacts/headless-compatibility.json"
    out.write_text(json.dumps(report, indent=2) + "\n")
    try:
        with (ROOT / "artifacts/headless-compatibility-engine.log").open("wb") as log, VecEnv(2, log=log) as env:
            catalog_vocab = Catalog().vocab
            # Catalog splits a newline-terminated text file; the server joins actual keys.
            if catalog_vocab[-1:] == [""]:
                catalog_vocab = catalog_vocab[:-1]
            assert env.envs[0].vocab() == catalog_vocab, "引擎/Python 词表顺序不一致"
            report["vocab_keys_matched"] = len(catalog_vocab)
            # Two independent processes receive identical requests/actions; compare actual arrays.
            for scenario, req in enumerate(requests):
                obs = env.reset([req, req])
                mode = 1 if req["mode"] == "run" else 0
                rng = np.random.default_rng(911 + scenario)
                snap, snap_step, captured = None, -2, False
                trace = hashlib.sha256()
                for step in range(1500):
                    left, right = obs
                    assert digest(left) == digest(right), f"同种子双进程观测不同：{scenario}/{step}"
                    report["paired_frames_compared"] += 1
                    trace.update(bytes.fromhex(digest(left)))
                    for o in obs:
                        assert int(o.header[0]) == 29
                        assert not o.stuck, f"引擎卡住：{scenario}/{step}"
                        for field in ("tok_feats", "tok_priv", "cand_feats"):
                            assert np.isfinite(getattr(o, field)).all(), f"非有限观测：{field}"
                    if left.done:
                        break
                    assert left.num_actions > 0 and left.num_actions == len(left.cand_ints)
                    counters[left.decision.name] += 2
                    extra = left.extra or {}
                    if "snapshot" in extra:
                        snap, snap_step = extra["snapshot"], step
                    elif "combat" in extra and snap and step == snap_step + 1 and not captured:
                        pools.add(extra["combat"], snap)
                        captured = True
                    if scenario < 2 or step < 4:
                        batch = collate_ragged(Ragged.from_obs(obs, np.array([mode, mode]))).to(cfg.actor_device)
                        with torch.inference_mode():
                            logits, values, _ = net.forward_phi(batch)
                            assert torch.isfinite(values).all().item()
                            for row, o in enumerate(obs):
                                assert torch.isfinite(logits[row, :o.num_actions]).all().item()
                            action = int(logits[0, :left.num_actions].argmax().item())
                        report["gpu_inference_rows"] += 2
                    else:
                        action = int(rng.integers(left.num_actions))
                    if mode == 1 and left.in_combat and report["snapshot_restore"] is None:
                        env.envs[0].snapshot(0)
                        advanced = env.envs[0].step(action)
                        restored = env.envs[0].restore(0)
                        assert digest(restored) == digest(left), "恢复后观测发生变化"
                        replayed = env.envs[0].step(action)
                        assert digest(replayed) == digest(advanced), "恢复后同动作结果不同"
                        env.envs[0].restore(0)
                        env.envs[0].drop(0)
                        report["snapshot_restore"] = "observation and next-action replay passed"
                    obs = env.step([action, action])
                else:
                    raise AssertionError(f"场景 {scenario} 超过步数上限，不能视为正常终局")
                report["episodes"].append({"scenario": scenario, "mode": req["mode"],
                                           "steps": step, "floor": left.floor, "victory": left.victory,
                                           "trace_sha256": trace.hexdigest(), "processes": 2})
                print(json.dumps(report["episodes"][-1]), flush=True)
                if scenario == len(requests) - 1 and not report["snapshot_practice"]:
                    candidates = [e for pool in pools.monster + pools.elite + pools.boss for e in pool]
                    assert candidates, "未取得直接选路后开战的有效玩家快照"
                    spec = cur._real(candidates, "act1")
                    requests.append(dict(mode="combat", spec=spec, **flags))
                    report["snapshot_practice"] = True
            assert report["snapshot_restore"] is not None
        assert before == {n: p._version for n, p in net.named_parameters()}
        report["status"] = "passed"
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = repr(exc)
        raise
    finally:
        report["decision_counts"] = dict(counters)
        report["seconds"] = round(time.monotonic() - started, 2)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        print(f"report: {out}", flush=True)


if __name__ == "__main__":
    main()
