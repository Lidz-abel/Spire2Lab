#!/usr/bin/env python3
"""Local launcher for the pinned AlphaDefect v0.114.0 trainer (stdlib only)."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from engine_fixes import apply_engine_fixes

ROOT = Path(__file__).resolve().parents[1]
UPSTREAM = ROOT / "references/AlphaDefect-Public"
RUNTIME = ROOT / "runtime/alphadefect-v0.114.0"
STATE = ROOT / "artifacts/local-runtime.json"
VERSION = "v0.114.0"
DOTNET_OLD = 'DOTNET = Path.home() / ".dotnet" / "dotnet"'
DOTNET_NEW = 'DOTNET = Path(os.environ["STSLAB_DOTNET"])  # local deployment adapter'


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def call(args, **kwargs):
    print("+ " + shlex.join(map(str, args)), flush=True)
    return subprocess.run(list(map(str, args)), check=True, **kwargs)


def pinned_commit():
    lock = json.loads((ROOT / "sources.lock.json").read_text())
    return next(s["commit"] for s in lock["sources"] if s["name"] == "AlphaDefect-Public")


def verify_source():
    head = subprocess.check_output(["git", "-C", str(UPSTREAM), "rev-parse", "HEAD"], text=True).strip()
    dirty = subprocess.check_output(["git", "-C", str(UPSTREAM), "status", "--porcelain"], text=True).strip()
    if head != pinned_commit() or dirty:
        raise ValueError("上游提交不匹配或研究副本有修改；请先核对 sources.lock.json")


def prepare(a):
    verify_source()
    python = Path(a.python).expanduser().absolute()
    dotnet = Path(a.dotnet).expanduser().resolve()
    for exe in (python, dotnet):
        if not exe.is_file() or not os.access(exe, os.X_OK):
            raise ValueError(f"不可执行：{exe}")
    call([dotnet, "--list-sdks"])
    call([python, "-I", "-c", "import torch,numpy; print(torch.__version__,numpy.__version__)"])
    manifest = {"commit": pinned_commit(), "version": VERSION, "patch": "env.DOTNET from STSLAB_DOTNET"}
    if RUNTIME.exists():
        if json.loads((RUNTIME / "local-provenance.json").read_text()) != manifest:
            raise ValueError("已有运行副本来源不匹配；保留它，使用新的运行目录")
        if DOTNET_NEW not in (RUNTIME / "python/sts2env/env.py").read_text():
            raise ValueError("已有运行副本缺少路径适配")
    else:
        RUNTIME.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=RUNTIME.parent) as tmp:
            staged = Path(tmp) / "tree"
            shutil.copytree(UPSTREAM / f"game-{VERSION}", staged,
                            ignore=shutil.ignore_patterns("bin", "obj", "__pycache__"))
            for name in ("LICENSE", "NOTICE.md"):
                shutil.copy2(UPSTREAM / name, staged / name)
            env_file = staged / "python/sts2env/env.py"
            code = env_file.read_text()
            if code.count(DOTNET_OLD) != 1:
                raise ValueError("上游 .NET 路径定义发生变化，停止自动适配")
            env_file.write_text(code.replace(DOTNET_OLD, DOTNET_NEW))
            write_json(staged / "local-provenance.json", manifest)
            staged.rename(RUNTIME)
    apply_engine_fixes(RUNTIME)
    settings = {"python": str(python), "dotnet": str(dotnet)}
    if STATE.exists():
        settings = {**json.loads(STATE.read_text()), **settings}
    if a.game_dir:
        settings["game_dir"] = str(Path(a.game_dir).expanduser().resolve())
    write_json(STATE, settings)
    print(f"运行副本已准备：{RUNTIME}")


def settings_env(a):
    if not STATE.exists():
        raise ValueError("先执行 prepare --python <解释器> --dotnet <SDK>")
    settings = json.loads(STATE.read_text())
    if a.game_dir:
        settings["game_dir"] = str(Path(a.game_dir).expanduser().resolve())
    elif os.environ.get("STS2_GAME_DIR"):
        settings["game_dir"] = str(Path(os.environ["STS2_GAME_DIR"]).resolve())
    env = dict(os.environ, STSLAB_DOTNET=settings["dotnet"],
               DOTNET_ROOT=str(Path(settings["dotnet"]).parent),
               DOTNET_CLI_TELEMETRY_OPTOUT="1", PYTHONDONTWRITEBYTECODE="1")
    if settings.get("game_dir"):
        env["STS2_GAME_DIR"] = settings["game_dir"]
    return settings, env


def game_errors(settings):
    if not settings.get("game_dir"):
        return ["尚未设置 v0.114.0 游戏目录：传入 --game-dir 或 STS2_GAME_DIR"]
    game = Path(settings["game_dir"])
    errors = []
    for item in ("sts2.dll", "GodotSharp.dll", "0Harmony.dll", "release_info.json",
                 "res/localization/completion.json"):
        if not (game / item).is_file():
            errors.append(f"缺少 {game / item}")
    for lang in ("eng", "zhs"):
        if not list((game / "res/localization" / lang).glob("*.json")):
            errors.append(f"缺少 res/localization/{lang}/*.json")
    info = game / "release_info.json"
    if info.is_file():
        version = json.loads(info.read_text()).get("version")
        if version != VERSION:
            errors.append(f"版本不匹配：{version}，目标 {VERSION}；不会改版本标签绕过检查")
    return errors


def require_game(settings):
    errors = game_errors(settings)
    if errors:
        raise ValueError("\n".join(errors))


def resolve_config(profile, run_dir=None):
    cfg = json.loads((ROOT / f"configs/ironclad-{profile}.json").read_text())
    cfg["run_dir"] = str(Path(run_dir).resolve() if run_dir else ROOT / "runs" / f"ironclad-{profile}")
    return cfg


def check(a, settings, env):
    # This is a dependency/model check, never an environment rollout or PPO run.
    output = ROOT / "artifacts/dependency-check.json"
    output.unlink(missing_ok=True)
    write_json(ROOT / "artifacts/preflight.json", {"status": "checking", "game_rollout_verified": False,
                                                 "ppo_update_verified": False})
    call([settings["python"], "-I", ROOT / "scripts/check_training.py", RUNTIME,
          ROOT / "configs", output], cwd=RUNTIME, env=env)
    errors = game_errors(settings)
    write_json(ROOT / "artifacts/preflight.json", {
        "dependency_report": str(output), "game_errors": errors,
        "game_rollout_verified": False, "ppo_update_verified": False,
        "next_step": "build then smoke" if not errors else "provide matching game files",
    })
    if errors:
        raise ValueError("依赖检查通过，但游戏运行尚未就绪：\n" + "\n".join(errors))


def engine_dll():
    return RUNTIME / "engine/Sts2Headless/bin/Release/net9.0/Sts2Headless.dll"


def build(a, settings, env):
    require_game(settings)
    fixes = apply_engine_fixes(RUNTIME)
    call([settings["dotnet"], "build", RUNTIME / "engine/Sts2Headless/Sts2Headless.csproj",
          "-c", "Release", f"-p:Sts2GameVersion={VERSION}",
          f"-p:Sts2GameDir={settings['game_dir']}"], cwd=RUNTIME, env=env)
    call([settings["dotnet"], engine_dll(), "selfcheck", "1"], cwd=RUNTIME, env=env)
    write_json(ROOT / "artifacts/engine-selfcheck.json", {
        "version": VERSION, "game_dir": settings["game_dir"], "selfcheck": "passed",
        "dll_sha256": hashlib.sha256(engine_dll().read_bytes()).hexdigest(),
        "game_fingerprint": game_fingerprint(settings),
        "engine_fixes": fixes,
    })


def game_fingerprint(settings):
    game = Path(settings["game_dir"])
    return {name: hashlib.sha256((game / name).read_bytes()).hexdigest()
            for name in ("sts2.dll", "GodotSharp.dll", "0Harmony.dll", "release_info.json")}


def require_engine(settings):
    require_game(settings)
    evidence = ROOT / "artifacts/engine-selfcheck.json"
    if not engine_dll().is_file() or not evidence.is_file():
        raise ValueError("先执行 build，通过上游 selfcheck")
    record = json.loads(evidence.read_text())
    if (record["game_dir"] != settings["game_dir"] or
            record.get("game_fingerprint") != game_fingerprint(settings) or
            record["dll_sha256"] != hashlib.sha256(engine_dll().read_bytes()).hexdigest()):
        raise ValueError("游戏目录或引擎已变化，需要重新 build / selfcheck")


def train(a, settings, env):
    cfg = resolve_config(a.profile, a.run_dir)
    if getattr(a, "config", None):
        cfg = json.loads(Path(a.config).read_text())
        cfg["run_dir"] = str(Path(a.run_dir or cfg["run_dir"]).resolve())
    if getattr(a, "total_steps", None) is not None:
        if a.total_steps <= 0:
            raise ValueError("total_steps 必须为正")
        cfg["total_steps"] = a.total_steps
    run = Path(cfg["run_dir"])
    if a.resume:
        if not (run / "latest.pt").is_file():
            raise ValueError("--resume 要求目录中已有 latest.pt")
    elif run.exists() and any(run.iterdir()):
        raise ValueError("从零训练要求空运行目录；续训使用 --resume，或指定新 --run-dir")
    require_engine(settings)
    run.mkdir(parents=True, exist_ok=True)
    config_file = run / "launch-config.json"
    previous = json.loads(config_file.read_text()) if config_file.exists() else {}
    write_json(config_file, cfg)
    def flat(d, prefix=""):
        result = {}
        for key, value in d.items():
            name = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict): result.update(flat(value, name))
            else: result[name] = value
        return result
    old, new = flat(previous), flat(cfg)
    status = json.loads((run / "status.json").read_text()) if (run / "status.json").exists() else {}
    event = {"time": time.time(), "resume": a.resume, "config": cfg,
             "note": getattr(a, "note", ""),
             "config_sha256": hashlib.sha256(config_file.read_bytes()).hexdigest(),
             "upstream_commit": pinned_commit(), "game_version": VERSION,
             "version": status.get("version", 0), "total_steps": status.get("total_steps", 0),
             "changed": sorted(k for k in old.keys() | new.keys() if old.get(k) != new.get(k)) if previous else []}
    with (run / "config-history.jsonl").open("a") as history:
        history.write(json.dumps(event, ensure_ascii=False) + "\n")
    args = [settings["python"], "-I", str(RUNTIME / "python/train_defect.py"), "--config", str(config_file)]
    print("+ " + shlex.join(args), flush=True)
    session = {"state": "starting", "started_at": time.time(), "config_path": str(config_file)}
    write_json(run / "monitor-session.json", session)
    try:
        with subprocess.Popen(args, cwd=RUNTIME, env=env) as process:
            session.update(state="running", pid=process.pid)
            write_json(run / "monitor-session.json", session)
            code = process.wait()
        session.update(state="completed" if code == 0 else "failed", returncode=code)
        if code:
            raise subprocess.CalledProcessError(code, args)
    except KeyboardInterrupt:
        session["state"] = "interrupted"
        raise
    except Exception:
        session["state"] = "failed"
        raise
    finally:
        session["ended_at"] = time.time()
        write_json(run / "monitor-session.json", session)


def run_eval_shards(command, out, uuids, env):
    """Keep each upstream worker's resume scan local and expose the usual result layout."""
    replay_dir = out / "A10/replays"
    replay_dir.mkdir(parents=True)
    workers = []
    try:
        for index, uuid in enumerate(uuids):
            shard = out / f"shard-{index}"
            (shard / "A10").mkdir(parents=True)
            (shard / "A10/replays").symlink_to(replay_dir, target_is_directory=True)
            results = shard / f"runs_s{index}.jsonl"
            results.touch()
            os.link(results, out / results.name)
            args = [*command, "--out", shard, "--device", "cuda:0", "--shard", f"{index}/{len(uuids)}"]
            with (shard / "console.log").open("w") as stream:
                workers.append(subprocess.Popen(list(map(str, args)), cwd=RUNTIME,
                               env=dict(env, CUDA_VISIBLE_DEVICES=uuid), stdout=stream, stderr=subprocess.STDOUT))
        while any(w.poll() is None for w in workers):
            if any(w.returncode not in (None, 0) for w in workers):
                raise RuntimeError("An evaluation shard failed; see shard logs")
            time.sleep(1)
        if any(w.returncode != 0 for w in workers):
            raise RuntimeError("An evaluation shard failed; see shard logs")
    finally:
        for w in workers:
            if w.poll() is None:
                w.terminate()
        for w in workers:
            try:
                w.wait(timeout=10)
            except subprocess.TimeoutExpired:
                w.kill()
                w.wait()


def evaluate(a, settings, env):
    seed_prefix = getattr(a, "seed_prefix", "STSLAB_VALID_")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", seed_prefix):
        raise ValueError("seed-prefix 只能包含英文字母、数字、下划线和连字符")
    if a.runs <= 0:
        raise ValueError("runs 必须为正")
    require_engine(settings)
    ckpt = Path(a.ckpt).resolve()
    if not ckpt.is_file():
        raise ValueError(f"检查点不存在：{ckpt}")
    out = Path(a.out).resolve()
    if out.exists() and any(out.iterdir()):
        raise ValueError("评测请使用空输出目录，避免混入旧检查点结果")
    out.mkdir(parents=True, exist_ok=True)
    frozen = out / "checkpoint.pt"
    shutil.copyfile(ckpt, frozen)  # train may atomically replace latest.pt during evaluation
    manifest = {"training_run": str(ckpt.parent), "checkpoint": str(ckpt),
                "checkpoint_sha256": hashlib.sha256(frozen.read_bytes()).hexdigest(),
                "runs": a.runs, "state": "running", "started_at": time.time(), "weights": getattr(a, "weights", "raw"),
                "seed_prefix": seed_prefix, "ascension": 10,
                "device": getattr(a, "device", "cuda:2"), "envs": getattr(a, "envs", 8)}
    manifest['engine_sha256'] = hashlib.sha256(engine_dll().read_bytes()).hexdigest()
    manifest['engine_selfcheck'] = json.loads((ROOT/'artifacts/engine-selfcheck.json').read_text())
    uuids = getattr(a, "shard_uuids", None)
    if uuids:
        manifest.update(device="cuda:0 per shard", shard_uuids=uuids, envs_per_shard=manifest["envs"])
    write_json(out / "eval-manifest.json", manifest)
    try:
        command = [settings["python"], "-I", RUNTIME / "tools/ability_test.py",
          "--character", "IRONCLAD", "--ckpt", frozen, "--asc", "10-10", "--runs", a.runs,
          "--envs", getattr(a, "envs", 8), "--seed-prefix", seed_prefix,
          "--req-extra", json.dumps({"obs_format": 29, "loop_cut": True,
                                     "stall_turns": 20}), "--time-cap", "1800"]
        if uuids:
            run_eval_shards(command, out, uuids, env)
        else:
            call([*command, "--device", manifest["device"], "--out", out], cwd=RUNTIME, env=env)
        manifest["state"] = "completed"
    except BaseException:
        manifest["state"] = "failed"
        raise
    finally:
        manifest["ended_at"] = time.time()
        write_json(out / "eval-manifest.json", manifest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("prepare", "check", "build", "train", "eval"):
        p = sub.add_parser(name)
        p.add_argument("--game-dir", help="含 sts2.dll、release_info.json 和 res/ 的准备目录")
        if name == "prepare":
            p.add_argument("--python", required=True)
            p.add_argument("--dotnet", required=True)
        elif name == "train":
            p.add_argument("--profile", choices=("smoke", "start"), default="smoke")
            p.add_argument("--run-dir")
            p.add_argument("--resume", action="store_true")
            p.add_argument("--config", help="完整训练 JSON，供受控标定实验使用")
            p.add_argument("--total-steps", type=int, help="累计总步数上限；续训时显式延长预算")
            p.add_argument("--note", default="", help="本次启动/配置变化的原因")
        elif name == "eval":
            p.add_argument("--ckpt", required=True)
            p.add_argument("--weights", choices=("raw", "ema"), default="raw",
                           help="Weight type already stored in the input checkpoint's state")
            p.add_argument("--out", required=True)
            p.add_argument("--runs", type=int, default=64)
            p.add_argument("--seed-prefix", default="STSLAB_VALID_", help="独立种子集前缀；默认固定验证集")
            p.add_argument("--device", default="cuda:2", help="独立评测设备")
            p.add_argument("--shard-uuids", nargs="+", help="Split the seed list across these GPU UUIDs")
            p.add_argument("--envs", type=int, default=8, help="并行评测环境数")
    a = parser.parse_args()
    try:
        if a.command == "prepare":
            prepare(a)
        else:
            settings, env = settings_env(a)
            {"check": check, "build": build, "train": train, "eval": evaluate}[a.command](a, settings, env)
    except (ValueError, OSError, subprocess.CalledProcessError) as e:
        print(f"未完成：{e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
