"""Portable Windows input checks and native filesystem, credential and process tests."""

import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from fs_fixtures import directory_link, make_public

from panread import approval, auth, bdpan, local, operations, proxy, share
from panread.client import Client
from panread.core import Entry, Error, Session
from panread.share_files import Checkpoint, output_root, save_one

WINDOWS = os.name == "nt"
UNSAFE = (
    "con",
    "NUL.log",
    "PrN .txt",
    "aux.tar.gz",
    "com1",
    "Lpt9.PDF",
    "COM².data",
    "CONIN$",
    "CONOUT$.txt",
    "bad.",
    "trailing ",
    "C:other",
    "x:stream",
    "a:b:$DATA",
    "a|b",
    "a?b",
    'a"b',
    "a*b",
    "a<b",
    "a>b",
    "x\\y",
    "📁" * 128,
)


@unittest.skipUnless(WINDOWS, "native Windows")
class PrivateFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve() / "中文 测试"
        self.home.mkdir()
        mock = patch.object(Path, "home", return_value=self.home)
        mock.start()
        self.addCleanup(mock.stop)
        self.session = Session(
            "/资料", "synthetic-token-" + "x" * 24, int(time.time()) + 900, True
        )

    def test_dpapi_only_and_no_plaintext_downgrade(self):
        self.assertIn("DPAPI", auth.page("/资料", 1, "test").decode())
        auth.save_new(self.session)
        path = auth.session_file()
        saved = json.loads(path.read_bytes())
        self.assertEqual(set(saved), {"dpapi_v1"})
        self.assertNotIn(self.session.token, path.read_text(encoding="ascii"))
        self.assertEqual(self.session, auth.load_session())
        damaged = "AAAA" + saved["dpapi_v1"][4:]
        for bad in (vars(self.session), {"dpapi_v1": damaged}, {"dpapi_v1": "bad"}):
            path.write_text(json.dumps(bad), encoding="ascii")
            with self.assertRaises(Error) as problem:
                auth.load_session()
            self.assertNotIn(self.session.token, str(problem.exception))

    def test_no_writes_if_dpapi_fails(self):
        with patch("panread._win32.dpapi", side_effect=Error("DPAPI")), self.assertRaises(Error):
            auth.save_new(self.session)
        self.assertFalse(list(auth.session_file().parent.iterdir()))

    def test_state_junction_and_aliases_are_not_followed(self):
        real = self.home / "unrelated"
        real.mkdir()
        directory_link(self.home / ".panread", real)
        with self.assertRaises(Error):
            auth.save_new(self.session)
        self.assertFalse(list(real.iterdir()))

    def test_existing_open_handles_block_logout_and_replacement(self):
        auth.save_new(self.session)
        path = auth.session_file()
        with path.open("rb"), self.assertRaises(Error):
            auth.logout()
        self.assertEqual(auth.load_session(), self.session)
        with local.guard_directory(path.parent, private=True), self.assertRaises(OSError):
            path.parent.rename(self.home / "replacement")
        auth.logout()
        self.assertFalse(path.exists())

    def test_unsafe_components_rejected_before_content_io(self):
        client = Client(self.session, Mock())
        for name in UNSAFE:
            with (
                self.subTest(name=name),
                patch.object(client, "lookup", return_value=Entry(name, 0, False, 1)),
                self.assertRaises(Error),
            ):
                client.get(name, self.home)
        client.http.stream.assert_not_called()
        for name in ("CONfig.txt", "company", "COM10", "常用文档 (新).txt", "📁" * 127):
            local.check_name(name)
        for path in ("C:foo", r"\drive-root", r"\\server\share", r"\\?\C:\root", r"\\.\NUL"):
            with self.subTest(path=path), self.assertRaises(Error):
                local.local_path(path)

    def test_mapped_or_unknown_drives_rejected_before_private_writes(self):
        from panread import _win32

        self.assertTrue(_win32.local_drive(self.home.anchor))
        for kind in (0, 1, 4):
            with self.subTest(kind=kind), patch.object(_win32, "_drive_type", return_value=kind):
                with self.assertRaisesRegex(Error, "本机磁盘"):
                    auth.save_new(self.session)
                with self.assertRaisesRegex(Error, "本机磁盘"):
                    local.local_path("相对 目录")
                self.assertEqual(list(self.home.iterdir()), [])

    def test_upload_configuration_and_ancestor_junctions_rejected(self):
        fake = self.home / "独立 配置"
        with patch.dict(os.environ, BDPAN_CONFIG_DIR=str(fake)):
            for folder in (fake, self.home / ".config" / "bdpan", self.home / ".bdpan"):
                folder.mkdir(parents=True)
                path = folder / "config.json"
                path.write_bytes(b"synthetic")
                with ExitStack() as stack, self.assertRaises(Error):
                    operations.local_file(path, stack)
                with self.assertRaises(Error):
                    output_root(folder, approval.new_id())
        alias = self.home / "alias"
        directory_link(alias, self.home)
        with ExitStack() as stack, self.assertRaises(Error):
            operations.local_file(alias / "独立 配置" / "config.json", stack)
        with self.assertRaises(Error):
            output_root(alias / "独立 配置", approval.new_id())

    def test_long_paths_binary_upload_download_and_checkpoint(self):
        first = self.home / ("资料" * 55)
        folder = first / ("第二级" * 37)
        self.assertGreater(len(str(folder)), 260)
        body = b"\x1a\x00\r\n\xff" + "测试📖".encode()
        name = "讲义 第一章📖.txt"
        digest = hashlib.sha256(body).hexdigest()
        try:
            client = Client(self.session, Mock())
            client.http.stream.return_value = io.BytesIO(body)
            with (
                patch.object(client, "lookup", return_value=Entry(name, len(body), False, 1)),
                patch.object(client, "_metadata", return_value=("synthetic", "")),
            ):
                result = client.get(name, folder, digest)
            self.assertEqual(result["file"], str(folder / name))
            with ExitStack() as stack:
                *_, view = operations.local_file(folder / name, stack)
                self.assertEqual(view["sha256"], digest)
            with patch.object(Path, "home", return_value=folder):
                auth.save_new(self.session)
                self.assertEqual(auth.load_session(), self.session)
                auth.logout()
                code = approval.new_id()
                approval.issue(code, {"name": name})
                approval.check(code, {"name": name}, consume=True)
                record = Checkpoint(code, output_root(folder, code), "profile")
                with record.locked("a" * 64, {}):
                    pass
                provider = Mock()
                provider.download.side_effect = lambda _, tmp: local.native(
                    Path(tmp) / name
                ).write_bytes(body)
                entry = bdpan.Item(name, "/src/" + name, "1", False, len(body))
                with record.locked():
                    self.assertEqual(save_one(provider, record, name, entry, ""), digest)
                    self.assertEqual(save_one(provider, record, name, entry, ""), digest)
                    provider.download.assert_called_once()
                    record.complete()
                self.assertFalse(local.native(record.path).exists())
        finally:
            if local.native(first).exists():
                shutil.rmtree(local.native(first))

    def test_insecure_and_hardlinked_checkpoint_rejected(self):
        for change in ("acl", "hardlink"):
            code = approval.new_id()
            record = Checkpoint(code, output_root(self.home, code), "profile")
            with record.locked("a" * 64, {}):
                pass
            state = record.path / "state"
            if change == "acl":
                make_public(state)
            else:
                os.link(state, self.home / "other")
            with self.subTest(change=change), self.assertRaises(Error), record.locked():
                self.fail("invalid checkpoint opened")

    def test_preview_checks_create_directory_right_even_if_access_returns_true(self):
        from panread import _win32

        folder = self.home / "禁止新建子目录"
        folder.mkdir()
        tool = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
        user = "*" + _win32._user()

        def acl(action, principal):
            subprocess.run(
                [str(tool), str(folder), action, principal],
                check=True,
                capture_output=True,
                timeout=10,
            )

        acl("/deny", user + ":(AD)")
        try:
            with (
                patch.object(os, "access", return_value=True),
                self.assertRaisesRegex(Error, "无权"),
            ):
                output_root(folder, approval.new_id())
            self.assertEqual(list(folder.iterdir()), [])
        finally:
            acl("/remove:d", user)


@unittest.skipUnless(WINDOWS, "native Windows")
class Adapter(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("PANREAD_TEST_BDPAN"), "optional official bdpan.exe")
    def test_official_exe_in_long_path_and_empty_profile(self):
        source = Path(os.environ["PANREAD_TEST_BDPAN"])
        self.assertTrue(source.is_absolute() and source.suffix.lower() == ".exe")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            folder = home / ("测试 路径" * 25) / ("工具 目录" * 25)
            binary = folder / "bdpan.exe"
            self.assertGreater(len(str(binary)), 260)
            try:
                with local.guard_directory(folder, parents=True):
                    shutil.copyfile(local.native(source), local.native(binary))
                    env = {
                        "USERPROFILE": str(home),
                        "HOME": str(home),
                        "APPDATA": str(home),
                        "LOCALAPPDATA": str(home),
                        "SystemRoot": os.environ["SystemRoot"],
                        "TEMP": str(home),
                        "TMP": str(home),
                        "PANREAD_BDPAN": str(binary),
                        "BDPAN_CONFIG_DIR": str(home / "隔离 配置"),
                    }
                    with patch.dict(os.environ, env, clear=True):
                        status = bdpan.Bdpan(proxy.resolve("direct")).status()
                    self.assertEqual(status["status"], "login_required")
                    self.assertFalse(status["authenticated"])
                    self.assertFalse(status["network_checked"])
            finally:
                if local.native(folder.parent).exists():
                    shutil.rmtree(local.native(folder.parent))

    def test_windows_search_is_exe_only_and_excludes_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            top = Path(tmp).resolve()
            cwd, trusted = top / "cwd", top / "工具 目录"
            cwd.mkdir()
            trusted.mkdir()
            for path in (cwd / "bdpan.exe", trusted / "bdpan.bat", trusted / "bdpan.cmd"):
                path.write_bytes(b"synthetic")
            with (
                patch.object(Path, "cwd", return_value=cwd),
                patch.dict(
                    os.environ, {"PATH": f".;{cwd};{trusted}", "PATHEXT": ".BAT;.CMD"}, clear=True
                ),
            ):
                with self.assertRaises(Error):
                    bdpan.executable_path()
                binary = trusted / "bdpan.exe"
                binary.write_bytes(b"synthetic")
                self.assertEqual(Path(bdpan.executable_path()), binary)
                for bad in (
                    "bdpan.exe",
                    "relative\\bdpan.exe",
                    str(binary.with_suffix(".cmd")),
                    str(binary) + ":stream.exe",
                ):
                    with patch.dict(os.environ, PANREAD_BDPAN=bad), self.assertRaises(Error):
                        bdpan.executable_path()

    def test_subprocess_utf8_argv_and_private_environment(self):
        code = (
            "import json,os,sys;"
            "print(json.dumps([sys.argv[1:],os.environ.get('https_proxy')],ensure_ascii=True))"
        )
        route = proxy.Route("env", "option", proxy.parse_endpoint("localhost:3456"))
        with patch.dict(os.environ, PANREAD_BDPAN=sys.executable):
            adapter = bdpan.Bdpan(route)
            argument = "第一章 (新) & %NAME% ! ^ 中文📖"
            result = adapter._run("-I", "-S", "-c", code, argument)
        self.assertEqual(result[0], [argument, "--json", "--no-check-update"])
        self.assertEqual(result[1], "http://localhost:3456")


class WindowsInputs(unittest.TestCase):
    """Exercise portable parsing on every host. Native handle tests stay Windows-only."""

    def test_nested_windows_names_before_transfer(self):
        folder = bdpan.Item("资料", "/资料", "1", True, 0)
        for name in UNSAFE:
            with self.subTest(name=name), patch.object(local, "WINDOWS", True):
                provider = Mock()
                provider.listing.return_value = [bdpan.Item(name, "/资料/" + name, "2", False, 1)]
                with self.assertRaises(Error):
                    share.inventory(provider, "synthetic", [folder])
                provider.listing.assert_called_once_with("synthetic", "/资料")
                provider.transfer.assert_not_called()
        with patch.object(local, "WINDOWS", True):
            for name in ("CONfig.txt", "COM10", "第一章 & 练习📖.txt", "📁" * 127 + "字"):
                local.check_name(name)

    @patch.object(local, "WINDOWS", True)
    def test_json_pipe_encodings_and_hidden_code(self):
        message = "链接：https://pan.baidu.com/s/1Example\r\n提取码：q7W8"
        for encoding in ("utf-8", "utf-8-sig", "utf-16", "gbk"):
            raw = message.encode(encoding)
            with (
                self.subTest(encoding=encoding),
                patch("sys.stdin", io.TextIOWrapper(io.BytesIO(raw))),
            ):
                self.assertEqual(
                    share.read_link("-"), "https://pan.baidu.com/s/1Example?pwd=q7W8"
                )
            payload = json.dumps({"path": "/资料/练习.txt"}, ensure_ascii=False)
            result = subprocess.CompletedProcess([], 0, stdout=payload.encode(encoding))
            self.assertEqual(bdpan.decode(result), json.loads(payload))

    def test_reject_overlong_command_before_launch(self):
        with (
            patch.dict(os.environ, PANREAD_BDPAN=sys.executable),
            patch.object(bdpan, "_run_process") as child,
        ):
            adapter = bdpan.Bdpan(proxy.Route("direct", "option"))
            with (
                patch.object(local, "WINDOWS", True),
                self.assertRaisesRegex(bdpan.Rejected, "长度"),
            ):
                adapter._run("transfer", "select", "📖" * 16500)
            child.assert_not_called()


class InterruptLifecycle(unittest.TestCase):
    """Exercise the Windows signal policy with a real local child on every platform."""

    def setUp(self):
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        self.command = [sys.executable, "-I", "-S", "-c", "import time; time.sleep(20)"]

    def test_launch_interrupt_and_second_interrupt_wait_for_exit(self):
        popen = subprocess.Popen
        events = []
        children = []

        def stop(process, kill):
            if process.poll() is None:
                kill()
                process.wait(timeout=5)

        def launch(*args, **kwargs):
            process = popen(*args, **kwargs)
            children.append(process)
            kill = process.kill
            self.addCleanup(stop, process, kill)

            def kill_with_interrupt():
                # A second console event arrives after cancellation has started.
                events.append("kill")
                signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
                kill()

            process.kill = kill_with_interrupt
            events.append("launch")
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
            return process

        with (
            patch.object(local, "WINDOWS", True),
            patch.object(subprocess, "Popen", side_effect=launch),
            self.assertRaises(KeyboardInterrupt),
        ):
            bdpan._run_process(self.command, timeout=5)
        self.assertEqual(events, ["launch", "kill"])
        self.assertIsNotNone(children[0].returncode)
        self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def test_timeout_and_spawn_error_restore_handler(self):
        with patch.object(local, "WINDOWS", True):
            with self.assertRaises(subprocess.TimeoutExpired):
                bdpan._run_process(self.command, timeout=0.05)
            self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)
            with (
                patch.object(subprocess, "Popen", side_effect=OSError),
                self.assertRaises(OSError),
            ):
                bdpan._run_process(self.command, timeout=5)
            self.assertIs(signal.getsignal(signal.SIGINT), signal.default_int_handler)

    def test_custom_sigint_policy_is_preserved(self):
        def handler(signum, frame):
            pass

        signal.signal(signal.SIGINT, handler)
        with patch.object(local, "WINDOWS", True), patch.object(subprocess, "run") as run:
            bdpan._run_process(self.command, timeout=3)
        run.assert_called_once_with(self.command, timeout=3, check=False)
        self.assertIs(signal.getsignal(signal.SIGINT), handler)


@unittest.skipUnless(WINDOWS, "native Windows")
class NativeDiagnostics(unittest.TestCase):
    def test_interrupt_during_launch_stops_child_before_temp_cleanup(self):
        # Deliver the Python SIGINT callback after CreateProcess but before Popen
        # returns to its caller. A real console event here would hit the test runner.
        original = signal.getsignal(signal.SIGINT)
        popen = subprocess.Popen
        children = []

        def interrupt_during_launch(*args, **kwargs):
            process = popen(*args, **kwargs)
            children.append(process)
            signal.getsignal(signal.SIGINT)(signal.SIGINT, None)
            return process

        with (
            tempfile.TemporaryDirectory() as home,
            patch.dict(os.environ, PANREAD_BDPAN=sys.executable),
            patch.object(subprocess, "Popen", side_effect=interrupt_during_launch),
        ):
            adapter = bdpan.Bdpan(proxy.Route("direct", "option"))
            try:
                with local.private_temp(Path(home).resolve()) as tmp:
                    with self.assertRaises(KeyboardInterrupt):
                        adapter._run("-I", "-S", "-c", "import time; time.sleep(30)", str(tmp))
                    self.assertEqual(len(children), 1)
                    self.assertIsNotNone(children[0].poll(), "late writer survived Ctrl+C")
                    self.assertIs(signal.getsignal(signal.SIGINT), original)
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=5)
                    if child.stdout:
                        child.stdout.close()

    def test_timeout_and_start_failure_restore_interrupt_handler(self):
        original = signal.getsignal(signal.SIGINT)
        with patch.dict(os.environ, PANREAD_BDPAN=sys.executable):
            adapter = bdpan.Bdpan(proxy.Route("direct", "option"))
            with self.assertRaisesRegex(Error, "超时"):
                adapter._run("-I", "-S", "-c", "import time; time.sleep(30)", timeout=0.1)
            self.assertIs(signal.getsignal(signal.SIGINT), original)
            with (
                patch.object(subprocess, "Popen", side_effect=OSError),
                self.assertRaisesRegex(Error, "启动失败"),
            ):
                adapter._run("version")
            self.assertIs(signal.getsignal(signal.SIGINT), original)

    def test_connectex_diagnostic_redacts_and_does_not_replay(self):
        data = {"code": 1, "error": "connectex: private-endpoint secret"}
        failed = subprocess.CompletedProcess([], 1, stdout=json.dumps(data).encode())
        endpoint = proxy.parse_endpoint("localhost:8765")
        with (
            patch.dict(os.environ, PANREAD_BDPAN=sys.executable),
            patch.object(bdpan, "_run_process", return_value=failed) as call,
        ):
            adapter = bdpan.Bdpan(proxy.Route("env", "option", endpoint))
            with self.assertRaisesRegex(Error, "Windows") as caught:
                adapter._run("transfer", "select")
            call.assert_called_once()
        for value in ("secret", "private-endpoint", "8765", "proxychains", "graftcp"):
            self.assertNotIn(value, str(caught.exception))
