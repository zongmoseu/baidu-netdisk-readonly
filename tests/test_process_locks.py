"""Independent processes contend for the same synthetic session, ticket or checkpoint."""

import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from panread import approval, auth
from panread.core import Error, Session
from panread.share_files import Checkpoint, output_root

CHILD = """
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from panread import approval, auth
from panread.core import Error
from panread.share_files import Checkpoint, output_root

mode, code = sys.argv[2:]
session = auth.load_session()
if session.root != '/test' or session.allow_write:
    raise RuntimeError
if mode == 'consume':
    print('ready', flush=True)
    sys.stdin.buffer.read(1)
    try:
        approval.check(code, {'action': 'test'}, consume=True)
    except Error:
        print('rejected')
    else:
        print('accepted')
elif mode == 'lock':
    record = Checkpoint(code, output_root(Path.home(), code), 'fixture')
    with record.locked():
        print('ready', flush=True)
        sys.stdin.buffer.read(1)
"""


class IndependentProcesses(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "临时 目录"
        self.home.mkdir()
        mock = patch.object(Path, "home", return_value=self.home)
        mock.start()
        self.addCleanup(mock.stop)
        auth.save_new(Session("/test", "fake-child-session-token", int(time.time()) + 600))
        self.code = approval.new_id()

    def child(self, action):
        source = Path(__file__).resolve().parents[1]
        return subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", CHILD, str(source), action, self.code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=self.home,
            env=dict(os.environ, HOME=str(self.home), USERPROFILE=str(self.home)),
        )

    def test_only_one_process_can_consume_a_plan(self):
        approval.issue(self.code, {"action": "test"})
        with ExitStack() as stack:
            workers = [stack.enter_context(self.child("consume")) for _ in range(5)]
            for worker in workers:
                self.assertEqual(worker.stdout.readline().strip(), b"ready")
            for worker in workers:
                worker.stdin.write(b"x")
                worker.stdin.flush()
            results = [worker.communicate(timeout=15) for worker in workers]
            self.assertTrue(all(worker.returncode == 0 for worker in workers))
        self.assertTrue(all(stderr == b"" for _, stderr in results))
        outcomes = [out.strip() for out, _ in results]
        self.assertEqual(outcomes.count(b"accepted"), 1)
        self.assertEqual(outcomes.count(b"rejected"), 4)
        self.assertFalse(approval.ticket_path(self.code).exists())

    def test_crashed_resume_releases_lock_without_losing_state(self):
        root = output_root(self.home, self.code)
        record = Checkpoint(self.code, root, "fixture")
        manifest = "a" * 64
        with record.locked(manifest, {}):
            pass
        with self.child("lock") as worker:
            try:
                self.assertEqual(worker.stdout.readline().strip(), b"ready")
                with self.assertRaises(Error), record.locked():
                    self.fail("concurrent resume acquired the lock")
            finally:
                worker.kill()
                worker.wait(timeout=10)
        with record.locked() as state:
            self.assertEqual(state, (manifest, {}))
            record.complete()
        self.assertFalse(record.path.exists())
