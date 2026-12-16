"""Read-only localhost dashboard for AlphaDefect logs; no third-party packages."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
LIMIT = 2000


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def read_lines(path, limit=LIMIT):
    """Bounded tail, ignoring only unfinished final lines; tolerate concurrent writes."""
    try:
        with path.open("rb") as f:
            f.seek(0, 2)
            end = f.tell()
            start = max(0, end - 8 * 1024 * 1024)
            f.seek(start)
            if start:
                f.readline()
            data = f.read()
    except OSError:
        return [], 0
    lines = data.split(b"\n")[:-1]
    records, malformed = [], 0
    for line in lines[-limit:]:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("not an object")
            records.append(row)
        except (ValueError, UnicodeDecodeError):
            malformed += 1
    return records, malformed


def clean(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean(v) for v in value]
    return value


def flatten(value, prefix=""):
    out = {}
    for key, val in value.items():
        key = f"{prefix}.{key}" if prefix else key
        if isinstance(val, dict):
            out.update(flatten(val, key))
        else:
            out[key] = val
    return out


def optional_number(value, scale=1):
    try:
        number = float(value) / scale
        return number if math.isfinite(number) else None
    except ValueError:
        return None  # Some drivers expose temperature/utilization as [N/A].


def practice_summary(row):
    # Upstream win_rate/combat_episodes cover only the progress slot, not all practice.
    groups = [v for k, v in row.get("cur", {}).items() if k not in ("run", "mid") and len(v) >= 4]
    episodes = sum(v[0] for v in groups)
    wins = sum(v[3] for v in groups)
    fresh = sum(v[2] for v in groups)
    return {"practice_episodes": episodes, "practice_win_rate": wins / episodes if episodes else None,
            "practice_fresh_steps": fresh}


def process_alive(session):
    try:
        pid = int(session["pid"])
        command = Path(f"/proc/{pid}/cmdline").read_bytes()
        return b"train_defect.py" in command and str(session["config_path"]).encode() in command
    except (KeyError, OSError, ValueError):
        return False


def evaluations(root, run):
    """Never attach evaluation rows to a run based only on the version number."""
    summaries = []
    for manifest in sorted((root / "artifacts").glob("*/eval-manifest.json")):
        meta = read_json(manifest)
        if meta.get("training_run") != str(run.resolve()):
            continue
        unique = {}
        for path in manifest.parent.glob("runs_s*.jsonl"):
            for row in read_lines(path, 10000)[0]:
                key = (row.get("version"), row.get("asc"), row.get("character"), row.get("seed"))
                unique[key] = row
        groups = {}
        for row in unique.values():
            groups.setdefault((row.get("version"), row.get("asc")), []).append(row)
        for (version, asc), rows in groups.items():
            n = len(rows)
            wins = sum(bool(r.get("win")) for r in rows)
            p = wins / n
            z = 1.96
            center = (p + z*z/(2*n)) / (1+z*z/n)
            half = z * math.sqrt(p*(1-p)/n+z*z/(4*n*n)) / (1+z*z/n)
            summaries.append({"name": manifest.parent.name, "version": version, "asc": asc,
                              "runs": n, "expected": meta.get("runs"), "win_rate": p,
                              "ci_low": center-half, "ci_high": center+half,
                              "floor_mean": sum(r.get("floor", 0) for r in rows)/n,
                              "stuck": sum(bool(r.get("stuck")) for r in rows),
                              "weights": "raw", "checkpoint_sha256": meta.get("checkpoint_sha256"),
                              "state": meta.get("state", "unknown")})
    return summaries


def available(root):
    entries = {f"plan-{p}": {"label": f"待启动 · {p}", "profile": p} for p in ("smoke", "start")}
    runs = root / "runs"
    if runs.exists():
        for path in sorted(runs.iterdir(), key=lambda p:p.stat().st_mtime):
            if path.is_dir() and not path.is_symlink():
                entries[path.name] = {"label": path.name, "path": path}
    return entries


def curriculum_state(run):
    root = run / "curriculum-audit"
    if not root.exists(): return {}
    actors = [read_json(p) for p in sorted(root.glob("actor-*-summary.json"))]
    rows = []
    for path in root.glob("actor-*.jsonl"):
        events, _ = read_lines(path, 5000)
        rows.extend(e for e in events if e.get("category") in ("boss3_chain", "boss3_second") and e.get("event") in ("stage", "end"))
    rows.sort(key=lambda e: e["time"])
    series = []; sums = Counter(); counts = Counter()
    for e in rows:
        prefix = e['category']
        if e['event'] == 'stage':
            k = prefix + '_' + e['stage']; r = e['resources']
            counts[k] += 1; sums[k+'_hp'] += r['hp']/max(1,r['max_hp']); sums[k+'_potions'] += r['potions']
        else:
            k = prefix + '_win'; counts[k] += 1; sums[k] += int(e['win'])
        data = {'time':e['time'], 'hours':(e['time']-rows[0]['time'])/3600}
        for k,n in counts.items():
            if k.endswith('_win'): data[k] = sums[k]/n
            else:
                data[k+'_hp'] = sums[k+'_hp']/n; data[k+'_potions'] = sums[k+'_potions']/n
        series.append(data)
    return {'accepted':read_json(root/'accepted-summary.json'), 'actors':actors,
            'series':series[-2000:], 'series_scope':'Recent actor event window; cumulative averages within window, not full-run win rate.'}


def state(root, key):
    entry = available(root)[key]  # whitelist: never interpret query strings as paths
    if "profile" in entry:
        return {"id": key, "label": entry["label"], "state": "尚未开始训练", "logs": [],
                "config": read_json(root / f"configs/ironclad-{entry['profile']}.json"),
                "events": [], "evaluations": [], "alerts": [], "deaths": {}, "bosses": {},
                "config_kind": "计划配置（尚未实际运行）", "session": {}, "checkpoint": None}
    run = entry["path"]
    cfg = read_json(run / "config.json") or read_json(run / "launch-config.json")
    logs, malformed = read_lines(run / "log.jsonl")
    events, _ = read_lines(run / "config-history.jsonl", 100)
    session = read_json(run / "monitor-session.json")
    status = read_json(run / "status.json")
    last = logs[-1] if logs else {}
    age = time.time() - last.get("time", session.get("started_at", time.time()))
    live = process_alive(session)
    label = ("运行中 · 等待首批更新" if not logs else "训练运行中") if live else {
        "completed": "训练进程正常结束", "failed": "训练进程异常退出",
        "interrupted": "训练已中断", "running": "进程已退出，退出状态待核实"}.get(session.get("state"), "未通过本地启动器记录状态")
    alerts = []
    # The engine's stall_turns rule ends a combat as a loss; it does not increment
    # the trainer's stuck counter. Surface it independently instead of hiding it.
    engine_log = run / "engine.log"
    stallcuts = 0
    if engine_log.exists():
        with engine_log.open('rb') as engine:
            engine.seek(max(0, engine_log.stat().st_size - 8*1024*1024))
            stallcuts = sum(line.startswith(b'[stallcut]') for line in engine)
    if stallcuts:
        alerts.append(f"引擎日志尾部 8 MiB 内记录了 {stallcuts} 次 stall_turns 规则判负；这是连续无伤害进展的战斗截断，独立于 stuck 计数，详情见 engine.log。")
    if live and age > 180:
        alerts.append("超过 180 秒未产生新更新：可能在初始化、编译或等待采样，请查看训练日志。")
    if last.get("nan_skipped", 0):
        alerts.append(f"最近更新跳过了 {last['nan_skipped']} 个非有限梯度小批。")
    if last.get("stuck", 0):
        alerts.append(f"最近批次有 {last['stuck']} 个卡住/截断局面，需要结合 engine.log 检查原因。")
    if last.get("approx_kl", 0) > 1.5 * cfg.get("target_kl", float("inf")):
        alerts.append("最近近似 KL 超过 1.5 × target_kl，检查更新幅度。")
    nonfinite = [k for k,v in flatten(last).items() if isinstance(v, float) and not math.isfinite(v)]
    if nonfinite:
        alerts.append("日志含非有限数值：" + ", ".join(nonfinite))
    if malformed:
        alerts.append(f"日志窗口中有 {malformed} 条完整但无法解析的记录；未完成写入的末行会等待下次刷新。")
    deaths, bosses = Counter(), {}
    for row in logs:
        deaths.update(row.get("run_deaths", {}))
        for name, pair in row.get("run_bosses", {}).items():
            totals = bosses.setdefault(name, [0, 0])
            totals[0] += pair[0]; totals[1] += pair[1]
    checkpoint = run / "latest.pt"
    selected = ("time version total_steps sps loss_pi loss_v loss_hl aux_win_loss aux_hp_loss fh_loss entropy "
                "entropy_macro entropy_map approx_kl clip_frac nan_skipped lr_now muon_lr health run_win_rate "
                "run_floor_mean run_reach_act2 run_reach_act3 win_rate macro_frac stale_steps dropped lag t_collect t_learn t_ppo "
                "stuck run_episodes combat_episodes boss_n boss_wins run_fresh_kind cur curriculum_audit").split()
    return {"id": key, "label": entry["label"], "state": label, "live": live, "age": age,
            "curriculum": curriculum_state(run), "config": cfg, "config_kind": "实际运行配置", "session": session, "status": status,
            "logs": [{**{k:r[k] for k in selected if k in r}, **practice_summary(r)} for r in logs], "events": events,
            "evaluations": evaluations(root, run), "alerts": alerts, "engine_stallcuts_window": stallcuts, "deaths": dict(deaths),
            "bosses": bosses, "checkpoint": {"bytes": checkpoint.stat().st_size,
            "time": checkpoint.stat().st_mtime} if checkpoint.exists() else None}


class Resources:
    def __init__(self, root):
        self.root = root
        self.latest = {}
        self.lock = threading.Lock()
        self.stop = threading.Event()

    def sample(self):
        previous = None
        while not self.stop.is_set():
            row = {"time": time.time(), "scope": "整台机器，包含其他任务"}
            try:
                cpu = list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
                total, idle = sum(cpu), cpu[3]+cpu[4]
                row["cpu_util"] = 100*(1-(idle-previous[1])/max(1,total-previous[0])) if previous else None
                previous = (total, idle)
                mem = {s.split(':')[0]: int(s.split()[1]) for s in Path('/proc/meminfo').read_text().splitlines()}
                row["ram_used_gib"] = (mem['MemTotal']-mem['MemAvailable'])/1048576
                row["ram_total_gib"] = mem['MemTotal']/1048576
                query = subprocess.run(["nvidia-smi", "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                                        "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=4)
                row["gpus"] = []
                for line in query.stdout.strip().splitlines():
                    idx,name,util,used,size,temp = [x.strip() for x in line.split(',')]
                    row["gpus"].append({"index":int(idx),"name":name,"util":optional_number(util),
                                         "used_gib":optional_number(used,1024),"total_gib":optional_number(size,1024),
                                         "temp":optional_number(temp)})
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                row["error"] = str(exc)
            with self.lock:
                self.latest = row
            path = self.root / "artifacts/monitor-resources.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as f:
                f.write(json.dumps(row) + "\n")
            self.stop.wait(10)


def serve(root, port):
    resources = Resources(root)
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parsed = urlparse(self.path)
            try:
                if parsed.path == "/":
                    body = (root / "monitor/index.html").read_bytes(); kind = "text/html; charset=utf-8"
                elif parsed.path == "/api/state":
                    entries = available(root)
                    key = parse_qs(parsed.query).get("run", [next(reversed(entries))])[0]
                    payload = state(root, key)
                    payload["runs"] = [{"id": k, "label": v["label"]} for k,v in entries.items()]
                    with resources.lock:
                        payload["resources"] = resources.latest.copy()
                    payload["compatibility"] = read_json(root / "artifacts/compatibility-summary.json")
                    payload["generated_at"] = time.time(); payload["window_limit"] = LIMIT
                    body = json.dumps(clean(payload), ensure_ascii=False, allow_nan=False).encode(); kind = "application/json"
                else:
                    self.send_error(404); return
            except KeyError:
                self.send_error(404, "Unknown run"); return
            self.send_response(200)
            self.send_header("Content-Type", kind); self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=resources.sample, daemon=True).start()
    print(f"Training monitor: http://127.0.0.1:{port}", flush=True)
    try:
        server.serve_forever()
    finally:
        resources.stop.set(); server.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    serve(ROOT, parser.parse_args().port)
