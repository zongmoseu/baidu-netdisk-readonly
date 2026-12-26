"""Offline contracts for the official bdpan adapter. No real login or files needed."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fs_fixtures import assert_private, directory_link

from panread import approval, bdpan, local, share
from panread.__main__ import main
from panread.core import Error
from panread.write_api import block_digest

LINK = "https://pan.baidu.com/s/" + "1Synthetic"
MESSAGE = "我分享的文件\n链接：" + LINK + "?from=example\n提取码：a1B2"
FULL = LINK + "?pwd=a1B2"
BIG_ID = "91" + "0" * 15 + "7"
TEST_TEXT = "试读".encode()


def row(path, fid, content=None):
    if content is None:
        return {"fs_id": fid, "path": path, "isdir": 1}
    return {
        "fs_id": fid,
        "path": path,
        "is_dir": False,
        "size": str(len(content)),
        "md5": block_digest(content),
    }


class InputTests(unittest.TestCase):
    def test_parses_text_and_drops_unrelated_query_fields(self):
        for value in (
            MESSAGE,
            FULL,
            MESSAGE.replace("：", ": "),
            "「" + FULL + "」。",
            MESSAGE.replace("pan.", "yun."),
            FULL + "&utm_id=000",
        ):
            self.assertEqual(share.parse_link(value), FULL)
        self.assertEqual(share.parse_link(LINK), LINK)
        self.assertEqual(share.parse_link(MESSAGE.replace("码：", "码 ")), FULL)
        self.assertEqual(share.parse_link(LINK, "a1B2"), FULL)
        self.assertEqual(share.parse_link(LINK.replace("https:", "http:")), LINK)
        with patch("getpass.getpass", return_value="a1B2"):
            self.assertEqual(share.read_link(LINK, True), FULL)

    def test_reject_nonmatching_or_ambiguous_input(self):
        for value in (
            "hello",
            LINK + "\n" + LINK,
            LINK.replace(".com/", ".com.invalid/"),
            LINK.replace("/s/", "/other/"),
            LINK + "/../another",
            LINK + "?pwd=",
            LINK + "?pwd=abc",
            FULL + "&pwd=0000",
            "https://not-a-link.invalid/?url=" + LINK,
            FULL + "\n提取码: zzz9",
            "x" * 65537,
            LINK.replace("/s/", "/s//"),
        ):
            with self.subTest(text=value[:40]), self.assertRaises(Error):
                share.parse_link(value)

    def test_unsafe_or_ambiguous_paths_and_ids(self):
        for obj in (
            row("/a/../b", "1"),
            row("/a\\b", "2"),
            row("/a\u202eb", "3"),
            row("/a ", "1"),
            row("/a", "--flag"),
            row("/a", 1.1),
            dict(row("/a", "2"), name="another"),
            {"path": "/bad", "type": "file"},
        ):
            with self.subTest(obj=obj), self.assertRaises(Error):
                bdpan.item(obj)
        with self.assertRaises(Error):
            bdpan.item(row("/other/item", "4"), "/inside", staged=True)
        self.assertEqual(bdpan.item(row("/a", BIG_ID)).fid, BIG_ID)
        self.assertEqual(
            bdpan.item({"name": "a", "type": "file", "size": 2}, "/inside", staged=True).remote,
            "/inside/a",
        )

    def test_error_redaction_even_on_zero_exit(self):
        for raw, code in [
            ({"code": 13003, "message": FULL}, 0),
            ({"errno": 13004, "url": FULL}, 0),
            ({"data": {"code": 406}}, 0),
            ({"code": 13072}, 0),
            ({"error": {"errno": 13071}}, 0),
            ({"status": "failed"}, 0),
            ({"code": FULL}, 1),
            ({"result": FULL}, 1),
            (False, 0),
            (None, 0),
        ]:
            with self.assertRaises(Error) as err:
                bdpan.decode(subprocess.CompletedProcess([], code, stdout=json.dumps(raw)))
            self.assertNotIn(LINK, str(err.exception))
            self.assertNotIn("a1B2", str(err.exception))
        with self.assertRaises(Error):
            bdpan.decode(subprocess.CompletedProcess([], 0, stdout=b"invalid"))

    def test_executable_must_be_absolute_and_installed(self):
        for value in ("./bdpan", "/not/a/real/binary"):
            with patch.dict(os.environ, PANREAD_BDPAN=value), self.assertRaises(Error):
                bdpan.Bdpan()

    def test_paging_and_collision_protection(self):
        with patch.dict(os.environ, PANREAD_BDPAN=sys.executable):
            cli = bdpan.Bdpan()
        data = {"data": {"items": [row("/a", 1)], "has_more": True}}
        with patch.object(cli, "_run", side_effect=[data, {"list": [row("/b", "2")]}]) as run:
            result = list(cli.listing(FULL))
            self.assertEqual([i.name for i in result], ["a", "b"])
            self.assertEqual(run.call_args.args[4], "2")
        with (
            patch.object(cli, "_run", side_effect=[data, [row("/A", "2")]]),
            self.assertRaises(Error),
        ):
            list(cli.listing(FULL))
        with patch.object(cli, "_run", return_value={}), self.assertRaises(Error):
            list(cli.listing(FULL))
        with self.assertRaises(Error):
            list(cli.listing(None, "/apps/bdpan/another"))
        with self.assertRaises(Error):
            cli.download("/apps/bdpan/another/hello", "/tmp")
        with self.assertRaises(Error):
            cli.transfer(FULL, ["1"], "/apps/bdpan/another")


class FakeBaidu:
    """Supply JSON via a mocked process boundary. All writes stay in a TemporaryDirectory."""

    def __init__(self):
        self.account = "test-account"
        self.source = "/shared"
        self.submitted = False
        self.stage = ""
        self.transfers = []
        self.downloads = []
        self.fail_at = None
        self.extra = False
        self.files = {
            "notes.txt": TEST_TEXT,
            "folder": None,
            "folder/b.txt": b"second",
            "folder/empty": None,
        }
        self.ids = {"notes.txt": BIG_ID, "folder": "2", "folder/b.txt": "3", "folder/empty": "4"}

    def listing(self, base, parent, shard):
        result = []
        for name, fid in self.ids.items():
            path = base + "/" + name
            if path.rpartition("/")[0] != parent:
                continue
            if not shard and not any(
                name == selected or name.startswith(selected + "/") for selected in self.chosen
            ):
                continue
            result.append(row(path, fid, self.files[name]))
        return result

    def __call__(self, cmd, **kwargs):
        assert cmd[0] == str(Path(sys.executable).resolve())
        assert cmd[-2:] == ["--json", "--no-check-update"]
        assert kwargs["stderr"] == subprocess.DEVNULL and kwargs["stdin"] == subprocess.DEVNULL
        assert "shell" not in kwargs
        args = cmd[1:-2]
        if args == ["version"]:
            data = {"version": "3.9.0"}
        elif args == ["whoami"]:
            data = {
                "authenticated": bool(self.account),
                "has_valid_token": bool(self.account),
                "uid": self.account,
            }
        elif args[:2] == ["transfer", "list"]:
            assert args[2] == FULL and args[3:7] == ["--page", "1", "--page-size", "100"]
            parent = args[-1] if "--source-dir" in args else self.source
            data = {"items": self.listing(self.source, parent, True), "has_more": False}
        elif args[:2] == ["transfer", "select"]:
            assert args[2] == FULL and args[3] == "--fsid" and args[5] == "--dir"
            self.transfers.append(args[4])
            self.chosen = [name for name, fid in self.ids.items() if fid in args[4].split(",")]
            self.stage = args[6]
            assert self.stage.startswith(bdpan.APP + "Panread-")
            data = {
                "code": 0,
                "status": "submitted" if self.submitted else "done",
                "task_id": "1234",
                "return_url": FULL,
            }
        elif args[0] == "ls":
            assert args[1].startswith(self.stage)
            data = self.listing(self.stage, args[1], False)
            if self.extra:
                data.append(row(args[1] + "/extra", "9", b"x"))
        elif args[0] == "download":
            assert args[1].startswith(self.stage + "/")
            self.downloads.append(args[1])
            name = args[1][len(self.stage) + 1 :]
            if self.fail_at == name:
                raise subprocess.TimeoutExpired(args, 1)
            (Path(args[2]) / Path(name).name).write_bytes(self.files[name])
            data = {"code": 0, "message": FULL}
        else:
            raise AssertionError("unexpected subprocess")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(data).encode())


class ShareCommands(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.out = self.home / "downloads"
        self.out.mkdir()
        self.fake = FakeBaidu()
        for mock in (
            patch.object(Path, "home", return_value=self.home),
            patch.dict(
                os.environ,
                PANREAD_BDPAN=sys.executable,
                PANREAD_PROXY="direct",
                PANREAD_PROXY_MODE="auto",
            ),
            patch("panread.bdpan.subprocess.run", side_effect=self.fake),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def execute(self, *args, status=0, msg=MESSAGE, out=None):
        commands = ["share", *args, "--json"]
        if args[0] not in ("list", "status"):
            commands.extend(["--out", str(out or self.out)])
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            redirect_stdout(stdout),
            redirect_stderr(stderr),
            patch("sys.stdin", io.StringIO(msg)),
        ):
            rc = main(commands)
        self.assertEqual(status, rc, stdout.getvalue())
        self.assertEqual(stderr.getvalue(), "")
        for secret in (LINK, "a1B2", BIG_ID, self.fake.account or "anonymous"):
            self.assertNotIn(secret, stdout.getvalue())
        return json.loads(stdout.getvalue())

    def test_listing_and_choice_never_transfer(self):
        self.assertEqual(self.execute("list")["items"][0]["path"], "notes.txt")
        self.assertEqual(self.execute("list", "--folder", "folder")["items"][0]["path"], "b.txt")
        self.assertEqual(self.execute("download")["status"], "choose")
        self.execute("download", "--pick", "missing", status=1)
        self.execute("download", "--pick", "folder", "--all", status=1)
        self.execute("list", "--folder", "../outside", status=1)
        self.assertEqual(self.fake.transfers, [])
        self.assertFalse(list(self.out.iterdir()))

    def test_single_file_one_time_plan_and_no_credentials_on_disk(self):
        args = ["download", "--pick", "notes.txt"]
        plan = self.execute(*args)
        self.assertEqual(plan["status"], "preview")
        self.assertTrue(plan["keeps_cloud_copy"])
        self.assertEqual(plan["bytes"], len(TEST_TEXT))
        code = plan["plan_id"]
        self.assertFalse(self.fake.transfers)
        self.assertNotIn(LINK, approval.ticket_path(code).read_text())
        report = self.execute(*args, "--apply", code)
        self.assertEqual(self.fake.transfers, [BIG_ID])
        self.assertEqual(report["status"], "verified")
        self.assertEqual((Path(report["local_dir"]) / "notes.txt").read_bytes(), TEST_TEXT)
        self.assertEqual(report["items"][0]["sha256"], hashlib.sha256(TEST_TEXT).hexdigest())
        self.assertTrue(report["items"][0]["md5_verified"])
        self.execute(*args, "--apply", code, status=1)
        self.execute("resume", code, status=1)
        self.assertEqual(len(self.fake.transfers), 1)
        self.assertFalse(list((self.home / ".panread").iterdir()))

    def test_reject_changed_inputs(self):
        code = self.execute("download", "--all")["plan_id"]
        args = ["download", "--all", "--apply", code]
        self.execute(*args, status=1, out=self.home)
        self.execute("download", "--pick", "folder", "--apply", code, status=1)
        self.fake.account = "another-account"
        self.execute(*args, status=1)
        self.fake.account = "test-account"
        self.fake.files["folder/b.txt"] = b"edited"
        self.execute(*args, status=1)
        self.assertEqual(self.fake.transfers, [])

    def test_pending_and_resume_without_retransfer_or_url(self):
        self.fake.submitted = True
        code = self.execute("download", "--all")["plan_id"]
        result = self.execute("download", "--all", "--apply", code)
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(result["task_id"], "1234")
        self.assertEqual(result["resume_id"], code)
        self.assertEqual(self.fake.downloads, [])
        state = self.home / ".panread" / ("share-" + code) / "state"
        assert_private(self, state)
        for value in (LINK, "a1B2", "notes.txt", "test-account"):
            self.assertNotIn(value, state.read_text())
        self.fake.extra = True
        self.assertEqual(self.execute("resume", code, status=1)["status"], "unverified")
        self.assertEqual(self.fake.downloads, [])
        self.fake.extra = False
        self.execute("resume", code, out=self.home, status=1)
        result = self.execute("resume", code, msg="")
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["files"], 2)
        self.assertEqual(result["folders"], 2)
        self.assertTrue((Path(result["local_dir"]) / "folder/empty").is_dir())
        self.assertEqual(len(self.fake.transfers), 1)

    def test_interrupted_then_resume_checks_completed_files(self):
        self.fake.fail_at = "notes.txt"
        code = self.execute("download", "--all")["plan_id"]
        report = self.execute("download", "--all", "--apply", code, status=1)
        self.assertEqual(report["status"], "unverified")
        self.fake.fail_at = None
        self.assertEqual(self.execute("resume", code)["status"], "verified")
        self.assertEqual(len(self.fake.transfers), 1)
        self.assertEqual(self.fake.downloads.count(self.fake.stage + "/folder/b.txt"), 1)

    def test_ctrl_c_reports_recovery_id_without_resubmitting(self):
        args = ["download", "--pick", "notes.txt"]
        code = self.execute(*args)["plan_id"]
        with patch.object(bdpan.Bdpan, "download", side_effect=KeyboardInterrupt):
            interrupted = self.execute(*args, "--apply", code, status=130)
            resumed = self.execute("resume", code, status=130)
        for result in (interrupted, resumed):
            self.assertFalse(result["ok"])
            self.assertEqual(result["status"], "unverified")
            self.assertEqual(result["resume_id"], code)
        self.assertEqual(self.execute("resume", code)["status"], "verified")
        self.assertEqual(len(self.fake.transfers), 1)

    def test_download_refuses_existing_foreign_file_and_symlink(self):
        self.fake.submitted = True
        code = self.execute("download", "--all")["plan_id"]
        root = Path(self.execute("download", "--all", "--apply", code)["local_dir"])
        directory_link(root / "folder", self.home)
        self.execute("resume", code, status=1)
        self.assertFalse((self.home / "b.txt").exists())
        if os.name == "nt":
            (root / "folder").rmdir()
        else:
            (root / "folder").unlink()
        (root / "folder").mkdir()
        (root / "folder/b.txt").write_bytes(b"foreign")
        self.execute("resume", code, status=1)
        self.assertEqual((root / "folder/b.txt").read_bytes(), b"foreign")
        self.assertEqual(self.fake.downloads, [])

    def test_resume_rejects_replaced_directory_and_changed_account(self):
        self.fake.submitted = True
        code = self.execute("download", "--all")["plan_id"]
        root = Path(self.execute("download", "--all", "--apply", code)["local_dir"])
        self.fake.account = "another"
        self.execute("resume", code, status=1)
        self.fake.account = "test-account"
        root.rename(self.home / "old")
        local.private_dir(root)
        self.execute("resume", code, status=1)
        self.assertEqual(self.fake.downloads, [])
        self.assertEqual(len(self.fake.transfers), 1)

    def test_interrupted_publication_reuses_checksum_without_retransfer(self):
        plan = self.execute("download", "--pick", "notes.txt")
        code = plan["plan_id"]
        publish = local.publish

        def interrupted(source, target, **kwargs):
            if Path(target).name == "notes.txt":
                raise PermissionError
            publish(source, target, **kwargs)

        with patch.object(local, "publish", side_effect=interrupted):
            result = self.execute("download", "--pick", "notes.txt", "--apply", code, status=1)
        self.assertEqual(result["resume_id"], code)
        self.assertEqual(result["status"], "unverified")
        self.assertFalse(list(Path(result["local_dir"]).iterdir()))
        self.assertEqual(self.execute("resume", code)["status"], "verified")
        self.assertEqual(len(self.fake.transfers), 1)

    @unittest.skipUnless(os.name == "nt", "Windows filename restrictions")
    def test_bad_nested_windows_name_blocks_preview_before_transfer(self):
        for bad in ("CON.txt", "x:stream", "abc.", "C:relative", "Lpt².zip"):
            self.fake.files = {"folder": None, "folder/" + bad: b"demo"}
            self.fake.ids = {"folder": "1", "folder/" + bad: "2"}
            with self.subTest(bad=bad):
                self.execute("download", "--pick", "folder", status=1)
        self.assertEqual(self.fake.transfers, [])
        self.assertFalse(list(self.out.iterdir()))

    def test_share_refuses_old_cli_or_uncertain_login_before_browsing(self):
        for responses in (
            [{"version": "3.8.4"}],
            [{"version": "3.9.0"}, {"authenticated": True, "uid": "unknown"}],
            [{"version": "3.9.0"}, {"authenticated": True, "has_valid_token": "false"}],
        ):
            with patch.object(bdpan.Bdpan, "_run", side_effect=responses) as run:
                result = self.execute("download", "--all", status=1)
                self.assertIn("bdpan", result["error"])
                self.assertEqual(run.call_count, len(responses))
        self.assertEqual(self.fake.transfers, [])

    def test_handled_authentication_failure(self):
        self.fake.account = None
        error = self.execute("list", status=1)
        self.assertIn("bdpan", error["error"])
        self.assertEqual(self.fake.transfers, [])

    def test_status_shows_version_and_login_without_a_link(self):
        report = self.execute("status", msg="")
        self.assertEqual(report["status"], "ready")
        self.assertEqual(report["bdpan_version"], "3.9.0")
        self.fake.account = None
        report = self.execute("status", msg="", status=1)
        self.assertFalse(report["ok"])
        self.assertEqual(report["status"], "login_required")
        with patch.object(bdpan.Bdpan, "_run", return_value={"version": "2.0.0"}):
            self.assertIn("3.9.0", self.execute("status", status=1)["error"])
        self.assertFalse(self.fake.transfers)

    def test_transfer_explicitly_rejected_versus_unknown(self):
        for exc, status in ((bdpan.Rejected("已拒绝"), "failed"), (Error("超时"), "unverified")):
            code = self.execute("download", "--all")["plan_id"]
            with patch.object(bdpan.Bdpan, "transfer", side_effect=exc) as transfer:
                report = self.execute("download", "--all", "--apply", code, status=1)
                transfer.assert_called_once()
            self.assertEqual(report["status"], status)
            self.assertEqual("resume_id" in report, status == "unverified")
            self.assertEqual((self.out / ("Panread-" + code)).exists(), status == "unverified")

    def test_unsafe_or_inadequate_output_rejected_before_transfer(self):
        indirect = self.home / "alias"
        directory_link(indirect, self.out)
        for folder in [indirect, self.home / ".panread", self.out / "missing"]:
            self.execute("download", "--all", status=1, out=folder)
        with patch("panread.share.shutil.disk_usage") as disk:
            disk.return_value.free = 0
            self.execute("download", "--all", status=1)
        self.assertEqual(self.fake.transfers, [])

    def test_corrupted_download_and_mutated_cloud_copy(self):
        args = ["download", "--pick", "notes.txt"]
        code = self.execute(*args)["plan_id"]

        def corrupt(remote, destination):
            (Path(destination) / "file").write_bytes(b"X" * len(TEST_TEXT))

        with patch.object(bdpan.Bdpan, "download", side_effect=corrupt):
            report = self.execute(*args, "--apply", code, status=1)
        self.assertIn("MD5", report["message"])
        self.assertFalse(list(Path(report["local_dir"]).iterdir()))
        self.fake.files["notes.txt"] = b"Y" * len(TEST_TEXT)
        self.assertIn("MD5", self.execute("resume", code, status=1)["message"])
        self.assertEqual(len(self.fake.transfers), 1)

    def test_no_replacement_of_edited_completed_file(self):
        self.fake.fail_at = "notes.txt"
        code = self.execute("download", "--all")["plan_id"]
        report = self.execute("download", "--all", "--apply", code, status=1)
        file = Path(report["local_dir"]) / "folder/b.txt"
        file.write_bytes(b"edited")
        self.fake.fail_at = None
        self.execute("resume", code, status=1)
        self.assertEqual(file.read_bytes(), b"edited")
        self.assertEqual(len(self.fake.transfers), 1)
