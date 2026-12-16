"""Sequential 16/32/64-env comparison from one immutable checkpoint; no formal training."""
import json
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]


def main():
    base_run = ROOT / "runs/ironclad-smoke"
    baseline = json.loads((base_run / "status.json").read_text())
    frozen = ROOT / "artifacts/checkpoints/calibration-base-v6.pt"
    if not frozen.exists():
        shutil.copyfile(base_run / "latest.pt", frozen)
    report = {"baseline_version": baseline["version"], "baseline_steps": baseline["total_steps"],
              "updates_per_trial": 4, "warmup_updates_excluded": 1, "trials": [], "status": "running"}
    out = ROOT / "artifacts/calibration.json"
    for count, actors, envs in ((16, 2, 8), (32, 2, 16), (64, 4, 16)):
        run = ROOT / f"runs/calibration-n{count}"
        if run.exists():
            raise RuntimeError(f"Refuse to overwrite trial: {run}")
        run.mkdir(parents=True)
        shutil.copyfile(frozen, run / "latest.pt")
        (run / "status.json").write_text(json.dumps({k: baseline[k] for k in ("version", "total_steps")}))
        cfg = json.loads((ROOT / "configs/ironclad-start.json").read_text())
        cfg.update(run_dir=str(run), actors=actors, envs_per_actor=envs,
                   total_steps=baseline["total_steps"] + 4 * cfg["batch_steps"], save_every=1)
        config = ROOT / f"artifacts/calibration-n{count}.json"
        config.write_text(json.dumps(cfg, indent=2) + "\n")
        trial = {"environments": count, "actors": actors, "envs_per_actor": envs,
                 "run_dir": str(run), "started_at": time.time(), "state": "running"}
        report["trials"].append(trial)
        out.write_text(json.dumps(report, indent=2) + "\n")
        with (ROOT / f"artifacts/calibration-n{count}.console.log").open("w") as log:
            code = subprocess.run([sys.executable, str(ROOT / "scripts/lab.py"), "train", "--config", str(config),
                                   "--run-dir", str(run), "--resume", "--note",
                                   f"阶段4：相同v6检查点/优化器，{count}环境，4批标定，排除首批启动开销"],
                                  stdout=log, stderr=subprocess.STDOUT, cwd=ROOT).returncode
        trial.update(ended_at=time.time(), returncode=code)
        if code:
            trial["state"] = "failed"; report["status"] = "failed"
            out.write_text(json.dumps(report, indent=2) + "\n")
            raise RuntimeError(f"Trial n={count} failed")
        rows = [json.loads(line) for line in (run / "log.jsonl").read_text().splitlines()]
        assert len(rows) >= 4
        warm = rows[1:]
        effective = (rows[-1]["total_steps"] - rows[0]["total_steps"]) / (rows[-1]["time"] - rows[0]["time"])
        trial.update(state="completed", versions=[r["version"] for r in rows],
                     steps=rows[-1]["total_steps"]-baseline["total_steps"],
                     steady_effective_sps=effective, median_logged_sps=statistics.median(r["sps"] for r in warm),
                     median_collect_s=statistics.median(r["t_collect"] for r in warm),
                     median_learn_s=statistics.median(r["t_learn"] for r in warm),
                     max_policy_lag=max(r["lag"] for r in rows),
                     stale_steps=sum(r["stale_steps"] for r in rows),
                     nan_skipped=sum(r["nan_skipped"] for r in rows), stuck=sum(r["stuck"] for r in rows),
                     wall_seconds=trial["ended_at"]-trial["started_at"])
        trial["engine_stall_turns_rule_losses"] = sum(
            s.startswith('[stallcut]') for s in (run / 'engine.log').read_text().splitlines())
        resource_file = ROOT / "artifacts/monitor-resources.jsonl"
        resources = [json.loads(s) for s in resource_file.read_text().splitlines()]
        resources = [r for r in resources if trial["started_at"]<=r["time"]<=trial["ended_at"]]
        trial["resource_samples"] = len(resources)
        cpu = [r['cpu_util'] for r in resources if r.get('cpu_util') is not None]
        trial['mean_machine_cpu_util'] = statistics.mean(cpu) if cpu else None
        trial["gpu_peak_used_gib"] = {str(i): max((g["used_gib"] for r in resources for g in r.get("gpus", [])
                                                 if g["index"] == i and g["used_gib"] is not None), default=None)
                                      for i in range(4)}
        trial["machine_ram_peak_gib"] = max((r.get("ram_used_gib", 0) for r in resources), default=None)
        out.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(trial), flush=True)
    safe = [r for r in report["trials"] if r["nan_skipped"] == 0 and r["stuck"] == 0]
    assert safe, "No clean trial; investigate before selecting"
    best = max(safe, key=lambda r:r["steady_effective_sps"])
    report.update(status="completed", recommended_environments=best["environments"],
                  recommendation_basis="highest measured steady effective sps among clean trials; short early-training comparison")
    out.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
