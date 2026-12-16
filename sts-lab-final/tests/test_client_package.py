import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from verify_client_package import REQUIRED_FILES, verify_package


def contents():
    files = {name: b"fixture" for name in REQUIRED_FILES - {"manifest.json"}}
    model = {"game_assembly_sha256": "game", "checkpoint_sha256": "frozen"}
    config = dict(model, endpoint="http://127.0.0.1:8770")
    for stem in ("vocab", "aliases", "no_downside_relics"):
        config[stem + "_sha256"] = hashlib.sha256(files["StsLabMod/" + stem + ".txt"]).hexdigest()
        if stem != "no_downside_relics": model[stem + "_sha256"] = config[stem + "_sha256"]
    files["StsLabMod/bridge-config.json"] = json.dumps(config).encode()
    manifest = {"package_schema": 2, "model": model,
                "package_files": {k: hashlib.sha256(v).hexdigest() for k, v in files.items()},
                "files": {k.removeprefix("StsLabMod/"): hashlib.sha256(v).hexdigest() for k, v in files.items() if k.startswith("StsLabMod/")},
                "validation": {"mod_sha256": hashlib.sha256(files["StsLabMod/StsLabMod.dll"]).hexdigest(), "checkpoint_sha256": "frozen"}}
    files["manifest.json"] = json.dumps(manifest).encode()
    return files


class PackageTests(unittest.TestCase):
    def verify(self, files, expected_sha=None):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "package.zip"
            with zipfile.ZipFile(path, "w") as archive:
                for name, data in files.items(): archive.writestr(name, data)
            return verify_package(path, expected_sha)

    def test_complete_manifested_package(self):
        result = self.verify(contents())
        self.assertTrue(result["verified"])
        self.assertEqual(result["live_acceptance"], "PENDING")

    def test_changed_missing_and_unlisted_files(self):
        for change in ("changed", "missing", "unlisted"):
            files = contents()
            if change == "changed": files["StsLabMod/StsLabMod.dll"] = b"changed"
            elif change == "missing": del files["windows/Test-StsLab.ps1"]
            else: files["extra.txt"] = b"unlisted"
            with self.subTest(change=change), self.assertRaises(ValueError): self.verify(files)

    def test_external_archive_identity(self):
        with self.assertRaisesRegex(ValueError, "archive SHA256"):
            self.verify(contents(), "wrong")

    def test_binary_must_match_validation(self):
        files = contents(); manifest = json.loads(files["manifest.json"])
        manifest["validation"]["mod_sha256"] = "old build"
        files["manifest.json"] = json.dumps(manifest).encode()
        with self.assertRaisesRegex(ValueError, "validated binary"): self.verify(files)

    def test_installer_manifest_cannot_disagree(self):
        files = contents(); manifest = json.loads(files["manifest.json"])
        manifest["files"]["vocab.txt"] = "different"
        files["manifest.json"] = json.dumps(manifest).encode()
        with self.assertRaisesRegex(ValueError, "installation file manifest"): self.verify(files)

    def test_game_binary_rejected_even_when_manifested(self):
        files = contents(); files["sts2.dll"] = b"not distributable"
        manifest = json.loads(files["manifest.json"])
        manifest["package_files"]["sts2.dll"] = hashlib.sha256(files["sts2.dll"]).hexdigest()
        files["manifest.json"] = json.dumps(manifest).encode()
        with self.assertRaisesRegex(ValueError, "unexpected binary"): self.verify(files)

    def test_archive_path_traversal_rejected(self):
        for name in ("../outside", "/absolute", "windows\\outside", "C:/outside"):
            files = contents(); files[name] = b"bad"
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "unsafe archive path"): self.verify(files)


if __name__ == "__main__": unittest.main()
