#!/usr/bin/env python3
"""Build a private client prototype package without shipping game assemblies."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import zipfile
from urllib.parse import urlsplit

from policy_service import ROOT, SEARCH_SECONDS, Policy, sha256
from verify_client_package import verify_package


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--checkpoint", type=Path, default=ROOT / "artifacts/eval-a10-round3-late_boss-final/checkpoint.pt")
    p.add_argument("--endpoint", default="http://127.0.0.1:8770")
    p.add_argument("--audit", type=Path, required=True, help="successful current-binary check_client_bridge audit.json")
    args = p.parse_args()
    endpoint = urlsplit(args.endpoint)
    try:
        endpoint.port
    except ValueError:
        p.error("endpoint contains an invalid port")
    if endpoint.scheme != "http" or endpoint.hostname not in ("localhost", "127.0.0.1", "::1") or endpoint.path not in ("", "/") or endpoint.query or endpoint.fragment or endpoint.username or endpoint.password:
        p.error("endpoint must be a loopback HTTP origin")
    audit = json.loads(args.audit.read_text())
    if audit.get("passed") is not True or audit.get("saved_frame_replays", 0) < 1:
        p.error("successful encoder/inference/saved-frame replay audit required")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    cfg = json.loads((ROOT / "artifacts/local-runtime.json").read_text())
    with open(out / "build.log", "w") as log:
        subprocess.run([cfg["dotnet"], "build", str(ROOT / "client/StsLabMod/StsLabMod.csproj"), "-c", "Release", "--no-restore", "--nologo"],
                       cwd=ROOT, env=dict(os.environ, DOTNET_CLI_HOME=str(ROOT / ".cache/dotnet")), stdout=log, stderr=subprocess.STDOUT, check=True)
    policy = Policy(args.checkpoint.resolve())
    binary = ROOT / "client/StsLabMod/bin/Release/net9.0/StsLabMod.dll"
    model = audit["model"]
    expected = policy.meta.copy()
    tier = audit.get("tier", "fast")
    if tier != "fast":
        if tier not in SEARCH_SECONDS or audit.get("search_outcomes", {}).get("searched", 0) < 1:
            raise ValueError("a search audit must contain a successful search")
        expected.update(search_enabled=True, search_budgets_ms={k: round(v * 1000) for k, v in SEARCH_SECONDS.items()})
    if audit["mod_sha256"] != sha256(binary) or model != expected:
        raise ValueError("current binary/model differs from the supplied successful audit")
    mod = out / "StsLabMod"; mod.mkdir()
    for src, name in [
        (ROOT / "client/StsLabMod/bin/Release/net9.0/StsLabMod.dll", "StsLabMod.dll"),
        (ROOT / "client/StsLabMod/StsLabMod.json", "StsLabMod.json"),
        (ROOT / "runtime/alphadefect-v0.114.0/engine/catalog/vocab.txt", "vocab.txt"),
        (ROOT / "runtime/alphadefect-v0.114.0/engine/catalog/aliases.txt", "aliases.txt"),
        (ROOT / "runtime/alphadefect-v0.114.0/engine/catalog/no_downside_relics.txt", "no_downside_relics.txt"),
        (ROOT / "references/AlphaDefect-Public/LICENSE", "LICENSE-AlphaDefect.txt"),
        (ROOT / "references/AlphaDefect-Public/NOTICE.md", "NOTICE-AlphaDefect.txt"),
        (ROOT / "references/STS2MCP/LICENSE", "LICENSE-STS2MCP.txt"),
        (ROOT / "client/THIRD_PARTY_NOTICES.txt", "THIRD_PARTY_NOTICES.txt"),
    ]:
        shutil.copy2(src, mod / name)
    settings = {key: policy.meta[key] for key in ("game_assembly_sha256", "vocab_sha256", "aliases_sha256", "checkpoint_sha256")}
    settings["no_downside_relics_sha256"] = sha256(mod / "no_downside_relics.txt")
    (mod / "bridge-config.json").write_text(json.dumps({"endpoint": args.endpoint, **settings}, indent=2) + "\n")
    shutil.copy2(ROOT / "docs/client-bridge.txt", out / "README.txt")
    shutil.copy2(ROOT / "docs/client-acceptance-checklist.txt", out / "ACCEPTANCE.txt")
    shutil.copytree(ROOT / "client/windows", out / "windows")
    validation = {"mod_sha256": audit["mod_sha256"], "checkpoint_sha256": policy.meta["checkpoint_sha256"],
                  "encoder_frames": audit["encoder"]["checkedFrames"], "decision_kinds": audit["decisions"],
                  "selection_checks": len(audit["encoder"]["selectionChecks"]), "flow_checks": len(audit["encoder"]["flowChecks"]),
                  "http_requests": audit["http_requests"], "saved_frame_replays": audit["saved_frame_replays"],
                  "tested_tier": audit.get("tier", "fast"), "search_outcomes": audit.get("search_outcomes", {}),
                  "transport": audit["transport"], "network_validated": audit["network_validated"],
                  "latency_ms": audit["latency_ms"], "limits": "Native objects/handler only; Godot UI, Windows scripts, SSH and actual execution await owner acceptance."}
    (out / "OFFLINE-VALIDATION.json").write_text(json.dumps(validation, indent=2) + "\n")
    packaged = [*sorted(mod.iterdir()), *sorted((out / "windows").iterdir()), out / "README.txt", out / "ACCEPTANCE.txt", out / "OFFLINE-VALIDATION.json"]
    manifest = {"package_schema": 2, "status": "offline candidate; live Windows validation pending", "model": model,
                "files": {f.name: sha256(f) for f in sorted(mod.iterdir())},
                "package_files": {f.relative_to(out).as_posix(): sha256(f) for f in packaged}, "validation": validation,
                "limitations": ["Godot UI and Windows scripts not executed offline", "live search needs a verified public replay prefix", "no full-run client acceptance yet",
                                "generic relic overlay uses existing Treasure encoding; separate training coverage unproven",
                                "headless loop/stall cut rules are not installed in the live client"]}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    with zipfile.ZipFile(out / "sts-lab-client-prototype.zip", "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for f in [*packaged, out / "manifest.json"]:
            archive.write(f, f.relative_to(out))
    verified = verify_package(out / "sts-lab-client-prototype.zip")
    (out / "package-audit.json").write_text(json.dumps(verified, indent=2) + "\n")
    print(json.dumps({"package": str(out / "sts-lab-client-prototype.zip"), "manifest": str(out / "manifest.json"), **verified}))


if __name__ == "__main__": main()
