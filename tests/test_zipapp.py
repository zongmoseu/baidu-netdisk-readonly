"""Distribution reproducibility without credentials, network or installed packages."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from panread import __version__


class DistributionTests(unittest.TestCase):
    def test_isolated_zipapp_with_separate_fake_bdpan_process(self):
        import runpy

        script = Path(__file__).resolve().parents[1] / "scripts" / "build_zipapp.py"
        if not script.is_file():
            self.skipTest("No source checkout")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "下载 资料"
            home.mkdir()
            runpy.run_path(str(script))["build"](home)
            app = home / "panread.pyz"
            cli = home / "simulated bdpan"
            cli.write_text(
                """#!/usr/bin/env python3
import json, sys
from pathlib import Path
args = sys.argv[1:-2]
assert sys.argv[-2:] == ['--json', '--no-check-update']
def entry(folder):
    return {'path': folder + '/讲义 第一章 & 练习📖.txt', 'fs_id': '333', 'size': 4, 'isdir': 0}
if args == ['version']:
    obj = {'version': '3.9.0'}
elif args == ['whoami']:
    obj = {'authenticated': True, 'has_valid_token': True, 'expires_at': 'test-time'}
elif args[:2] == ['transfer', 'list']:
    obj = {'code': 0, 'items': [entry('/example')], 'has_more': False}
elif args[:2] == ['transfer', 'select']:
    assert args[3:6] == ['--fsid', '333', '--dir']
    with Path('stage').open('x') as stream:
        stream.write(args[6])
    obj = {'status': 'submitted'}
elif args[0] == 'ls':
    assert args[1] == Path('stage').read_text()
    obj = [entry(args[1])]
elif args[0] == 'download':
    assert args[1] == Path('stage').read_text() + '/讲义 第一章 & 练习📖.txt'
    (Path(args[2]) / '讲义 第一章 & 练习📖.txt').write_bytes(b'test')
    obj = {'code': 0}
else:
    raise AssertionError
print(json.dumps(obj))
""",
                encoding="utf-8",
            )
            if os.name == "nt":
                # Use a real Windows executable. Python treats each first argument as
                # a script name. No .bat shim, shell or symlink privilege is required.
                fixture = cli.read_text(encoding="utf-8").replace(
                    "args = sys.argv[1:-2]", "args = [Path(sys.argv[0]).name, *sys.argv[1:-2]]"
                )
                for command in ("version", "whoami", "transfer", "ls", "download"):
                    (home / command).write_text(fixture, encoding="utf-8")
                cli = Path(sys.executable)
            else:
                cli.chmod(0o700)
            sandbox = {
                "HOME": str(home),
                "PATH": os.path.dirname(sys.executable) + os.pathsep + os.defpath,
                "PANREAD_BDPAN": str(cli),
                "PANREAD_PROXY": "direct",
                "PYTHONUTF8": "1",
            }
            if os.name == "nt":
                sandbox.update(USERPROFILE=str(home), SystemRoot=os.environ["SystemRoot"])
            message = "链接：https://pan.baidu.com/s/" + "1Example 提取码：z0A1"

            def call(*args, stdin=message):
                result = subprocess.run(
                    [sys.executable, "-I", "-S", str(app), "share", *args, "--json"],
                    env=sandbox,
                    cwd=home,
                    capture_output=True,
                    encoding="utf-8",
                    input=stdin,
                    timeout=20,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("z0A1", result.stdout + result.stderr)
                return json.loads(result.stdout)

            self.assertEqual(call("list")["items"][0]["path"], "讲义 第一章 & 练习📖.txt")
            args = ["download", "--out", "."]
            plan = call(*args)
            self.assertFalse((home / "stage").exists())
            submitted = call(*args, "--apply", plan["plan_id"])
            self.assertEqual(submitted["status"], "submitted")
            saved = call("resume", submitted["resume_id"], "--out", ".", stdin="")
            self.assertEqual(saved["status"], "verified")
            self.assertEqual(
                (Path(saved["local_dir"]) / "讲义 第一章 & 练习📖.txt").read_bytes(), b"test"
            )
            self.assertFalse((home / ".panread/session.json").exists())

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
