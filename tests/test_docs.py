"""Fails if a setting is added without documentation, or if docs/configuration.md is stale."""
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class TestConfigDocs(unittest.TestCase):
    def test_every_setting_is_documented_and_file_is_current(self):
        r = subprocess.run([sys.executable, str(ROOT / "tools" / "gen_config_docs.py"), "--check"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
