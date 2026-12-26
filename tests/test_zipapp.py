"""Distribution reproducibility without credentials, network or installed packages."""

import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from panread import __version__


class DistributionTests(unittest.TestCase):
    def test_zipapp(self):
        # A wheel-only installation can be tested without the repository's build script.
        root = Path(__file__).resolve().parents[1]
        script = root / "scripts" / "build_zipapp.py"
        if not script.is_file():
            self.skipTest("No source checkout")
        import runpy

        builder = runpy.run_path(str(script))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            digest = builder["build"](out)
            self.assertEqual(digest, builder["build"](out / "second"))
            app = out / "panread.pyz"
            self.assertEqual(hashlib.sha256(app.read_bytes()).hexdigest(), digest)
            with ZipFile(app) as zf:
                self.assertEqual(set(zf.namelist()), {"__main__.py", *builder["FILES"]})
                for name in builder["FILES"]:
                    self.assertEqual(
                        zf.read(name), (root / name).read_bytes().replace(b"\r\n", b"\n")
                    )
            version = subprocess.check_output(
                [sys.executable, "-I", "-S", str(app), "--version"], cwd=tmp, text=True
            )
            self.assertEqual(version.strip(), "panread " + __version__)
