"""File management and human approval exercised against an in-memory Netdisk."""

import hashlib
import io
import json
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from fs_fixtures import assert_private, file_link, make_public

from panread import approval, auth, operations
from panread.__main__ import main
from panread.core import Entry, Error, Session
from panread.write_api import block_digest


class Cloud:
    def __init__(self):
        self.session = Session("/测试区", "local-only-" + "x" * 15, int(time.time()) + 3600, True)
        self.rows = {
            "alpha.txt": Entry("alpha.txt", 3, False, 1, 123, block_digest(b"abc")),
            "folder": Entry("folder", 0, True, 2),
            "folder/empty": Entry("folder/empty", 0, True, 3),
            "folder/test.md": Entry("folder/test.md", 7, False, 4, 5),
        }
        self.calls = []
        self.next_id = 10

    def entries(self, path="."):
        return (e for e in self.rows.values() if operations.parent(e.name) == path)

    def relative(self, name):
        assert name.startswith(self.session.root + "/")
        return name[len(self.session.root) + 1 :]

    def upload(self, target, handle, size, digests):
        self.calls.append(("upload", target))
        dest = self.relative(target)
        handle.seek(0)
        data = handle.read()
        assert len(data) == size
        assert digests == [block_digest(data)]
        self.rows[dest] = Entry(dest, size, False, self.next_id, digest=block_digest(data))
        return {"errno": 0, "fs_id": self.next_id, "path": target}

    def mkdir(self, target):
        self.calls.append(("mkdir", target))
        dest = self.relative(target)
        self.rows[dest] = Entry(dest, 0, True, self.next_id)
        return {"errno": 0, "path": target, "fs_id": self.next_id}

    def manage(self, operation, source, target):
        self.calls.append((operation, source, target))
        old = self.relative(source)
        for name, item in list(self.rows.items()):
            if name != old and not name.startswith(old + "/"):
                continue
            if operation != "copy":
                del self.rows[name]
            if operation != "delete":
                dest = self.relative(target) + name[len(old) :]
                self.next_id += 1
                self.rows[dest] = replace(item, name=dest, fid=self.next_id)
        return {"errno": 0, "info": [{"errno": 0}]}


class ManagementTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.cloud = Cloud()
        for mock in (
            patch.object(Path, "home", return_value=self.home),
            patch("panread.operations.time.sleep"),
            patch("panread.operations.Writer", return_value=self.cloud),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        auth.save_new(self.cloud.session)

    def run_plan(self, *args, **kwargs):
        before = len(self.cloud.calls)
        plan = operations.run(self.cloud, *args, **kwargs)
        self.assertEqual(plan["status"], "preview")
        self.assertEqual(len(self.cloud.calls), before)
        result = operations.run(self.cloud, *args, **kwargs, apply=plan["plan_id"])
        self.assertEqual(result["status"], "verified")
        self.assertEqual(len(self.cloud.calls), before + 1)
        self.assertFalse(approval.ticket_path(plan["plan_id"]).exists())
        return result

    def test_mkdir_copy_move_rename_and_directory_copy(self):
        self.run_plan("mkdir", target="folder/new")
        self.run_plan("cp", "alpha.txt", "folder/new/b.txt")
        self.run_plan("mv", "folder/new/b.txt", "moved.txt")
        self.run_plan("rename", "moved.txt", "final.txt")
        report = self.run_plan("cp", "folder", "backup")
        self.assertEqual(report["files"], 1)
        self.assertEqual(report["folders"], 2)
        self.assertIn("backup/empty", self.cloud.rows)
        self.assertIn("alpha.txt", self.cloud.rows)
        self.assertIn("final.txt", self.cloud.rows)
        self.assertEqual(
            self.cloud.calls[1], ("copy", "/测试区/alpha.txt", "/测试区/folder/new/b.txt")
        )

    def test_read_only_existing_session(self):
        value = vars(self.cloud.session).copy()
        del value["allow_write"]
        auth.session_file().write_bytes(auth.encode_session(value))
        self.cloud.session = auth.load_session()
        self.assertFalse(self.cloud.session.allow_write)
        report = operations.run(self.cloud, "mkdir", target="safe")
        self.assertEqual(report["status"], "read_only")
        self.assertNotIn("plan_id", report)
        with self.assertRaisesRegex(Error, "只读"):
            operations.run(self.cloud, "mkdir", target="safe", apply=approval.new_id())
        self.assertEqual(self.cloud.calls, [])

    def test_strict_paths_and_clobber_prevention(self):
        for args in (
            ("mkdir", None, "/outside"),
            ("mkdir", None, "../outside"),
            ("mkdir", None, "folder//dir"),
            ("mkdir", None, "folder/../dir"),
            ("rm", "."),
            ("rm", "folder/empty/"),
            ("rm", "alpha.txt "),
            ("mkdir", None, "folder"),
            ("mv", "folder", "folder/in"),
            ("cp", "folder", "FOLDER/in"),
            ("cp", "alpha.txt", "Alpha.txt"),
            ("rename", "alpha.txt", "folder/in"),
            ("mv", "alpha.txt", "folder"),
            ("mv", "alpha.txt", "missing/in"),
            ("cp", "alpha.txt", "alpha.txt/in"),
        ):
            with self.subTest(args=args), self.assertRaises(Error):
                operations.run(self.cloud, *args)
        self.assertFalse(self.cloud.calls)

    def test_change_action_target_session_or_source_cancels_preview(self):
        code = operations.run(self.cloud, "cp", "alpha.txt", "copy")["plan_id"]
        for kind, target in [("mv", "copy"), ("cp", "different")]:
            with self.assertRaises(Error):
                operations.run(self.cloud, kind, "alpha.txt", target, apply=code)
        self.cloud.rows["alpha.txt"] = replace(self.cloud.rows["alpha.txt"], fid=98)
        with self.assertRaisesRegex(Error, "变化"):
            operations.run(self.cloud, "cp", "alpha.txt", "copy", apply=code)
        auth.logout()
        with self.assertRaisesRegex(Error, "尚未连接"):
            operations.run(self.cloud, "cp", "alpha.txt", "copy", apply=code)
        self.assertFalse(self.cloud.calls)

    def test_delete_each_requires_separate_human_decision(self):
        with patch("panread.approval.delete_prompt", side_effect=Error("取消")) as confirm:
            plan = operations.run(self.cloud, "rm", "alpha.txt")
            confirm.assert_not_called()
            self.assertTrue(plan["requires_separate_confirmation"])
            with self.assertRaisesRegex(Error, "取消"):
                operations.run(self.cloud, "rm", "alpha.txt", apply=plan["plan_id"])
            confirm.assert_called_once()
            self.assertFalse(self.cloud.calls)
            self.assertFalse(approval.ticket_path(plan["plan_id"]).exists())
        with patch("panread.approval.delete_prompt") as confirm:
            self.run_plan("rm", "alpha.txt")
            self.run_plan("rm", "folder/empty")
            self.assertEqual(confirm.call_count, 2)
        self.assertEqual(self.cloud.calls[0], ("delete", "/测试区/alpha.txt", None))

    def test_nonempty_folder_including_empty_child(self):
        del self.cloud.rows["folder/test.md"]
        with self.assertRaisesRegex(Error, "--recursive"):
            operations.run(self.cloud, "rm", "folder")
        with patch("panread.approval.delete_prompt") as confirm:
            result = self.run_plan("rm", "folder", recursive=True)
            confirm.assert_called_once()
        self.assertEqual(result["folders"], 1)
        self.assertEqual(list(self.cloud.rows), ["alpha.txt"])

    def test_recheck_after_confirmation(self):
        code = operations.run(self.cloud, "rm", "folder", recursive=True)["plan_id"]

        def add_file(summary):
            self.cloud.rows["folder/new"] = Entry("folder/new", 2, False, 8)

        with (
            patch("panread.approval.delete_prompt", side_effect=add_file),
            self.assertRaisesRegex(Error, "变化"),
        ):
            operations.run(self.cloud, "rm", "folder", apply=code, recursive=True)
        self.assertFalse(self.cloud.calls)

    def test_tty_requires_exact_filename(self):
        for typed in ["", "yes", "file.txt", "sub/test.txt", "test.txt"]:
            stream = io.StringIO(typed + "\n")
            stream.isatty = lambda: True
            stderr = io.StringIO()
            stderr.isatty = lambda: True
            with patch("sys.stdin", stream), redirect_stderr(stderr):
                if typed == "test.txt":
                    approval.delete_prompt({"path": "sub/test.txt"})
                else:
                    with self.assertRaisesRegex(Error, "单独确认"):
                        approval.delete_prompt({"path": "sub/test.txt"})

    def test_pipe_cannot_supply_deletion_confirmation(self):
        with (
            patch("sys.stdin", io.StringIO("alpha.txt\n")),
            patch("panread.approval.confirm_in_browser", return_value=False) as ask,
            self.assertRaisesRegex(Error, "未获单独确认"),
        ):
            approval.delete_prompt({"path": "alpha.txt"})
        ask.assert_called_once()

    def test_cli_rejects_force_and_abbreviations(self):
        for opt in ("--yes", "-f", "--force", "--app", "--confirm-delete"):
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(main(["rm", "alpha.txt", opt, "secret-value", "--json"]), 1)
            self.assertNotIn("secret-value", output.getvalue())
        self.assertEqual(self.cloud.calls, [])

    def test_session_plan_lifetime_and_atomic_consumption(self):
        details = {"file": "sample", "kind": "mkdir"}
        code = approval.new_id()
        issued = approval.issue(code, details)
        path = approval.ticket_path(code)
        assert_private(self, path)
        self.assertNotIn("sample", path.read_text())
        with patch("time.time", return_value=issued["expires_at_unix"]), self.assertRaises(Error):
            approval.check(code, details)

        def apply(_):
            try:
                approval.check(code, details, consume=True)
                return 1
            except Error:
                return 0

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(apply, range(10))), 1)

    def test_invalid_or_insecure_tickets(self):
        for code in ("a", "../file", "", "X" * 24):
            with self.assertRaises(Error):
                approval.ticket_path(code)
        code = approval.new_id()
        approval.issue(code, {})
        file = approval.ticket_path(code)
        make_public(file)
        with self.assertRaises(Error):
            approval.check(code, {})
        file.unlink()
        file_link(file, auth.session_file())
        with self.assertRaises(Error):
            approval.check(code, {})

    def test_locked_plan_cannot_be_consumed_by_another_caller(self):
        code = approval.new_id()
        approval.issue(code, {"kind": "sample"})
        path = approval.ticket_path(code)
        with path.open("rb") as handle:
            if os.name != "nt":
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX)
            with self.assertRaises(Error):
                approval.check(code, {"kind": "sample"}, consume=True)
            self.assertTrue(path.exists())
        approval.check(code, {"kind": "sample"}, consume=True)
        self.assertFalse(path.exists())

    def test_json_cli_preview_and_apply_using_isolated_login(self):
        def call(*args):
            output = io.StringIO()
            with (
                patch("panread.__main__.Client", return_value=self.cloud),
                redirect_stdout(output),
            ):
                self.assertEqual(main([*args, "--json"]), 0)
            self.assertNotIn(self.cloud.session.token, output.getvalue())
            return json.loads(output.getvalue())

        command = ["mkdir", "本周"]
        report = call(*command)
        self.assertEqual(report["status"], "preview")
        self.assertFalse(self.cloud.calls)
        actual = call(*command, "--apply", report["plan_id"])
        self.assertEqual(actual["status"], "verified")
        self.assertTrue(actual["ok"])
        self.assertEqual(self.cloud.calls, [("mkdir", "/测试区/本周")])

    def test_upload_detects_changed_local_input_and_verifies_digest(self):
        local = self.home / "sample.bin"
        local.write_bytes(b"first")
        code = operations.run(self.cloud, "upload", local, "test.bin")["plan_id"]
        local.write_bytes(b"other")
        with self.assertRaisesRegex(Error, "变化"):
            operations.run(self.cloud, "upload", local, "test.bin", apply=code)
        report = self.run_plan("upload", local, "test.bin")
        self.assertEqual(report["sha256"], hashlib.sha256(b"other").hexdigest())

    def test_upload_refuses_private_state_and_links(self):
        f = self.home / "file"
        f.write_bytes(b"aa")
        link = self.home / "symlink"
        file_link(link, f)
        alias = self.home / "alias"
        os.link(auth.session_file(), alias)
        for path in (link, alias, auth.session_file()):
            with self.assertRaises(Error):
                operations.run(self.cloud, "upload", path, "something")
        self.assertFalse(self.cloud.calls)

    def test_only_report_verified_after_readback(self):
        for response, status in [({"taskid": 10}, "submitted"), ({}, "unverified")]:
            code = operations.run(self.cloud, "mkdir", target="pending")["plan_id"]
            with patch.object(self.cloud, "mkdir", return_value=response) as post:
                result = operations.run(self.cloud, "mkdir", target="pending", apply=code)
                self.assertEqual(result["status"], status)
                post.assert_called_once()

    def test_same_size_wrong_upload_is_unverified(self):
        local = self.home / "sample.txt"
        local.write_bytes(b"123")
        code = operations.run(self.cloud, "upload", local, "test")["plan_id"]

        def wrong(*args):
            self.cloud.rows["test"] = Entry("test", 3, False, 6, digest=block_digest(b"456"))
            return {"errno": 0}

        with patch.object(self.cloud, "upload", side_effect=wrong):
            report = operations.run(self.cloud, "upload", local, "test", apply=code)
        self.assertEqual(report["status"], "unverified")

    def test_no_remote_md5_falls_back_to_sha256_stream(self):
        local = self.home / "sample.txt"
        local.write_bytes(b"xyz")
        code = operations.run(self.cloud, "upload", local, "test")["plan_id"]
        self.cloud.verify_content = Mock()

        def write_file(*args):
            self.cloud.rows["test"] = Entry("test", 3, False, 8)
            return {"errno": 0}

        with patch.object(self.cloud, "upload", side_effect=write_file):
            report = operations.run(self.cloud, "upload", local, "test", apply=code)
        self.assertEqual(report["status"], "verified")
        self.cloud.verify_content.assert_called_once_with(
            self.cloud.rows["test"], hashlib.sha256(b"xyz").hexdigest()
        )
