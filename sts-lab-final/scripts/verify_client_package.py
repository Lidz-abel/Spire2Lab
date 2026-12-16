#!/usr/bin/env python3
"""Verify the frozen client archive without loading its binaries or connecting."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import zipfile

from policy_service import sha256

REQUIRED_FILES = {
    "StsLabMod/" + name for name in ("StsLabMod.dll", "StsLabMod.json", "bridge-config.json", "vocab.txt", "aliases.txt", "no_downside_relics.txt",
                                     "LICENSE-AlphaDefect.txt", "NOTICE-AlphaDefect.txt", "LICENSE-STS2MCP.txt", "THIRD_PARTY_NOTICES.txt")
} | {"README.txt", "ACCEPTANCE.txt", "OFFLINE-VALIDATION.json", "manifest.json"} | {
    "windows/" + name for name in ("Bridge.Common.ps1", "Install-StsLab.ps1", "Test-StsLab.ps1", "Start-StsLabTunnel.ps1")
}


def verify_package(path, expected_sha=None):
    digest = sha256(path)
    if expected_sha and digest != expected_sha:
        raise ValueError("archive SHA256 mismatch")
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError("duplicate archive paths")
        for name in names:
            item = PurePosixPath(name)
            if item.is_absolute() or ".." in item.parts or "\\" in name or ":" in name:
                raise ValueError("unsafe archive path")
        if archive.testzip() is not None:
            raise ValueError("archive CRC failure")
        manifest = json.loads(archive.read("manifest.json"))
        if manifest["package_schema"] != 2:
            raise ValueError("unsupported package manifest")
        if not REQUIRED_FILES <= set(names):
            raise ValueError("required delivery files missing")
        if set(names) != set(manifest["package_files"]) | {"manifest.json"}:
            raise ValueError("unmanifested or missing archive content")
        for name, checksum in manifest["package_files"].items():
            if hashlib.sha256(archive.read(name)).hexdigest() != checksum:
                raise ValueError("package file checksum mismatch: " + name)
        mod_files = {name.removeprefix("StsLabMod/"): checksum for name, checksum in manifest["package_files"].items() if name.startswith("StsLabMod/")}
        if manifest["files"] != mod_files:
            raise ValueError("installation file manifest differs from archive manifest")
        for name in names:
            if name.lower().endswith((".dll", ".pt", ".pth", ".pck", ".so", ".log", ".bin")) and name != "StsLabMod/StsLabMod.dll":
                raise ValueError("unexpected binary/model/raw output in distributable: " + name)
        config = json.loads(archive.read("StsLabMod/bridge-config.json"))
        for key in ("game_assembly_sha256", "checkpoint_sha256", "vocab_sha256", "aliases_sha256"):
            if config[key] != manifest["model"][key]:
                raise ValueError("configuration/model mismatch: " + key)
        for stem in ("vocab", "aliases", "no_downside_relics"):
            if config[stem + "_sha256"] != manifest["package_files"]["StsLabMod/" + stem + ".txt"]:
                raise ValueError("catalog/config mismatch: " + stem)
        if manifest["validation"]["mod_sha256"] != manifest["package_files"]["StsLabMod/StsLabMod.dll"]:
            raise ValueError("packaged Mod differs from validated binary")
        if manifest["validation"]["checkpoint_sha256"] != config["checkpoint_sha256"]:
            raise ValueError("packaged model differs from validated model")
        return {"verified": True, "zip_sha256": digest, "files": len(names),
                "checkpoint_sha256": config["checkpoint_sha256"], "live_acceptance": "PENDING"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip", type=Path, required=True)
    parser.add_argument("--sha256")
    args = parser.parse_args()
    print(json.dumps(verify_package(args.zip, args.sha256), indent=2))
