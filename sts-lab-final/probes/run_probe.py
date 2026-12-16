"""Run the upstream-API study example in independent processes; no training."""
import argparse
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument("--dotnet", required=True, help="Path to an installed .NET 9 dotnet executable")
parser.add_argument("--output", type=Path, required=True, help="New evidence directory; existing paths are refused")
args = parser.parse_args()
args.output.mkdir(parents=True, exist_ok=False)
dll = ROOT / "probes/SimProbe/bin/Release/net9.0/SimProbe.dll"
summary = []
for policy in ("end-turn", "first-legal"):
    for seed in ("STSLABSTUDY1", "STSLABSTUDY2", "STSLABSTUDY3"):
        results = []
        for repeat in range(2):
            stem = args.output / f"{policy}-{seed}-{repeat}"
            try:
                process = subprocess.run(
                    [args.dotnet, str(dll), seed, policy],
                    capture_output=True, text=True, timeout=60,
                )
                stem.with_suffix(".stdout").write_text(process.stdout)
                stem.with_suffix(".stderr").write_text(process.stderr)
                result = json.loads(process.stdout)
                result["process_exit_code"] = process.returncode
            except subprocess.TimeoutExpired:
                result = {"error": "process_timeout", "timeout_seconds": 60}
            except json.JSONDecodeError:
                result = {"error": "invalid_result_json"}
            stem.with_suffix(".json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
            results.append(result)
        success = all(r.get("process_exit_code") == 0 and "error" not in r for r in results)
        summary.append({
            "policy": policy, "seed": seed, "processes_ok": success,
            "observed_trace_matches": success and results[0]["observed_trace_sha256"] == results[1]["observed_trace_sha256"],
            "result_matches": success and results[0] == results[1],
            "outcome": results[0].get("outcome"),
            "floors": results[0].get("FloorsVisited"),
            "combat_decisions": results[0].get("combat_decisions"),
        })
(args.output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
print(json.dumps(summary, indent=2))
raise SystemExit(0 if all(r["processes_ok"] and r["result_matches"] for r in summary) else 1)
