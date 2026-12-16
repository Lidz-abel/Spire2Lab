import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
from engine_fixes import apply_engine_fixes


class EngineFixTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runtime = Path(self.temp.name)
        self.meta = json.loads((ROOT/'patches/native-combat-outcome-v0.114.0.json').read_text())
        self.target = self.runtime/self.meta['file']
        self.target.parent.mkdir(parents=True)
        source = ROOT/'references/AlphaDefect-Public/game-v0.114.0'/self.meta['file']
        self.target.write_bytes(source.read_bytes())

    def test_pinned_source_patch_and_repeated_application(self):
        apply_engine_fixes(self.runtime)
        self.assertEqual(hashlib.sha256(self.target.read_bytes()).hexdigest(), self.meta['after_sha256'])
        expected = self.target.read_bytes()
        apply_engine_fixes(self.runtime)
        self.assertEqual(self.target.read_bytes(), expected)

    def test_unknown_source_is_preserved(self):
        self.target.write_text(self.target.read_text()+'\n// unrelated local edit\n')
        expected = self.target.read_bytes()
        with self.assertRaisesRegex(ValueError, 'Unknown RunSession'):
            apply_engine_fixes(self.runtime)
        self.assertEqual(self.target.read_bytes(), expected)


if __name__ == '__main__':
    unittest.main()
