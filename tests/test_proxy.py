"""Offline tests for share networking. All accounts and addresses are synthetic."""

import io
import json
import os
import secrets
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlunsplit

from panread import bdpan, proxy
from panread.__main__ import main
from panread.core import Error

HTTP = "http://127.0.0.1:31820"
SOCKS = "socks5://127.0.0.1:32051"
TEST_PASSWORD = secrets.token_hex(12)


def proxy_with_login(scheme, address):
    return urlunsplit((scheme, f"person:{TEST_PASSWORD}@{address}", "", "", ""))


class Configuration(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.tmp = Path(home.name).resolve()
        self.helper = self.tmp / "helper with spaces"
        self.helper.write_text("test fixture")
        self.helper.chmod(0o700)
        self.env = {"HOME": str(self.tmp), "PATH": str(self.tmp), "PANREAD_BDPAN": sys.executable}
        for mock in (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(proxy, "windows_settings", return_value=None),
            patch.object(
                proxy.request, "getproxies_macosx_sysconf", return_value={}, create=True
            ),
            patch.object(
                proxy.request, "proxy_bypass", side_effect=proxy.request.proxy_bypass_environment
            ),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def test_default_direct_with_no_settings(self):
        with patch.object(proxy, "helper_path") as helper:
            self.assertEqual(
                proxy.resolve().public(), {"mode": "direct", "source": "none", "scheme": None}
            )
        helper.assert_not_called()

    def test_system_proxy_and_custom_port(self):
        system = proxy.request.getproxies_macosx_sysconf
        system.return_value = {"http": HTTP, "https": "http://localhost:35463"}
        route = proxy.resolve()
        self.assertEqual((route.mode, route.source), ("env", "system"))
        self.assertEqual(route.endpoint.port, 35463)
        system.return_value = {"socks": "socks://localhost:34567"}
        route = proxy.resolve()
        self.assertEqual(route.endpoint.scheme, "socks5")
        self.assertEqual(route.endpoint.address, "127.0.0.1")
        self.assertEqual(route.endpoint.port, 34567)

    def test_priority_and_no_persistent_changes(self):
        proxy.request.getproxies_macosx_sysconf.return_value = {"https": HTTP}
        os.environ.update(ALL_PROXY=SOCKS, HTTPS_PROXY="gateway.invalid:3111", https_proxy=HTTP)
        self.assertEqual(proxy.resolve().endpoint.url, HTTP)
        os.environ["PANREAD_PROXY"] = "socks5h://localhost:36660"
        self.assertEqual(proxy.resolve().endpoint.port, 36660)
        self.assertEqual(proxy.resolve("auto").source, "environment")
        self.assertEqual(proxy.resolve(SOCKS).endpoint.port, 32051)
        before = os.environ.copy()
        with proxy.resolve("direct").invocation(["bdpan"]) as (cmd, opts):
            self.assertEqual(cmd, ["bdpan"])
            self.assertFalse(proxy.PROXY_KEYS.intersection(k.lower() for k in opts["env"]))
            self.assertEqual(opts["env"]["NO_PROXY"], "*")
        self.assertEqual(os.environ.copy(), before)

    def test_all_proxy_and_socks_proxy(self):
        for key, value in (
            ("ALL_PROXY", SOCKS),
            ("all_proxy", SOCKS),
            ("SOCKS_PROXY", "localhost:32051"),
        ):
            with patch.dict(os.environ, {key: value}):
                self.assertEqual(proxy.resolve().endpoint.scheme, "socks5")
                self.assertEqual(proxy.resolve().source, "environment")
        with patch.dict(os.environ, REQUEST_METHOD="GET", HTTP_PROXY=HTTP):
            self.assertEqual(proxy.resolve().mode, "direct")

    def test_exclusions_are_not_ignored(self):
        for exclude in (
            "*",
            "pan.baidu.com",
            "d.pcs.baidu.com:443",
            ".baidu.com",
            "*.baidu.com",
            "baidupcs.com",
        ):
            with (
                self.subTest(exclude=exclude),
                patch.dict(os.environ, HTTPS_PROXY=HTTP, NO_PROXY=exclude),
            ):
                self.assertEqual(proxy.resolve().source, "bypass")
                self.assertEqual(proxy.resolve().mode, "direct")
                with self.assertRaisesRegex(Error, "免代理"):
                    proxy.resolve(mode="proxychains")
                with self.assertRaisesRegex(Error, "免代理"):
                    proxy.resolve(HTTP)
        with patch.dict(
            os.environ, HTTPS_PROXY=HTTP, no_proxy="127.0.0.1,localhost,unrelated.invalid"
        ):
            self.assertEqual(proxy.resolve().mode, "env")

    def test_invalid_url_and_config_injection(self):
        for url in (
            "",
            "http://",
            "http://host.invalid:-1",
            "https://example.invalid:0",
            "socks5://localhost:65536",
            "socks5://localhost:bad",
            "ftp://localhost",
            "https://host.invalid/extra",
            "host.invalid:3128?secret=example",
            "127.0.0.1:2#extra",
            HTTP + "\n[ProxyList]\nhttp other 99",
            "http://localhost:3\r",
            "http://localhost:",
            "http://127.0.0.999:23",
            "http://[broken",
            "http://local host:80",
            proxy_with_login("socks5", "localhost:1234"),
            "http://[::1%bad]:443",
        ):
            with self.subTest(url=url), self.assertRaises(Error) as problem:
                proxy.resolve(url)
            self.assertNotIn(TEST_PASSWORD, str(problem.exception))
        with self.assertRaises(Error):
            proxy.resolve(HTTP, "not-a-route")

    def test_ipv6_hostnames_and_authenticated_proxy_stay_in_env(self):
        for url in (
            "http://[::1]:3130",
            "socks5://gateway.invalid:2099",
            "https://proxy.invalid:4000",
            proxy_with_login("http", "127.0.0.1:32000"),
        ):
            with self.subTest(url=url), patch.dict(os.environ, HTTPS_PROXY=url):
                route = proxy.resolve()
                self.assertEqual(route.mode, "env")
                self.assertNotIn(
                    TEST_PASSWORD, repr(route.endpoint) + repr(route) + json.dumps(route.public())
                )
                with route.invocation(["one", "two"]) as (cmd, opts):
                    self.assertEqual(cmd, ["one", "two"])
                    self.assertEqual(opts["env"]["HTTPS_PROXY"], url)
                    if os.name == "nt":
                        self.assertNotIn("https_proxy", opts["env"])
                    else:
                        self.assertEqual(opts["env"]["https_proxy"], url)
                    self.assertNotIn(TEST_PASSWORD, repr(cmd))
                with self.assertRaises(Error):
                    proxy.resolve(mode="proxychains")

    @unittest.skipUnless(os.name == "posix", "POSIX proxy helper")
    def test_helper_selection_and_explicit_failures(self):
        with patch.dict(os.environ, HTTPS_PROXY=HTTP):
            self.assertEqual(proxy.resolve().mode, "env")
            with self.assertRaisesRegex(Error, "proxychains4"):
                proxy.resolve(mode="proxychains")
            p = self.tmp / "proxychains4"
            p.symlink_to(self.helper)
            with patch.object(sys, "platform", "darwin"):
                self.assertEqual(proxy.resolve().mode, "proxychains")
            self.assertEqual(proxy.resolve(mode="env").mode, "env")
            with patch.dict(os.environ, PANREAD_PROXY_MODE="env"):
                self.assertEqual(proxy.resolve().mode, "env")
                self.assertEqual(proxy.resolve(mode="proxychains").mode, "proxychains")
            for path in ("./relative", "/nonexistent/path"):
                with patch.dict(os.environ, PANREAD_PROXYCHAINS=path), self.assertRaises(Error):
                    proxy.resolve()
            self.helper.chmod(0o777)
            with (
                patch.dict(os.environ, PANREAD_PROXYCHAINS=str(self.helper)),
                self.assertRaises(Error),
            ):
                proxy.resolve()
        with self.assertRaises(Error):
            proxy.resolve("direct", "proxychains")
        with self.assertRaises(Error):
            proxy.resolve("auto", "proxychains")

    @unittest.skipUnless(os.name == "posix", "POSIX proxy helper")
    def test_linux_requires_explicit_graftcp_mode(self):
        (self.tmp / "graftcp").symlink_to(self.helper)
        (self.tmp / "proxychains4").symlink_to(self.helper)
        with patch.object(sys, "platform", "linux"), patch.dict(os.environ, HTTPS_PROXY=HTTP):
            self.assertEqual(proxy.resolve().mode, "env")
            self.assertEqual(proxy.resolve(mode="graftcp").helper, str(self.helper))
            with patch.dict(os.environ, PANREAD_GRAFTCP=str(self.helper)):
                self.assertEqual(proxy.resolve().mode, "env")
                with patch.dict(os.environ, PANREAD_PROXY_MODE="graftcp"):
                    self.assertEqual(proxy.resolve().mode, "graftcp")
                    self.assertEqual(proxy.resolve(mode="env").mode, "env")
                    self.assertEqual(proxy.resolve(mode="proxychains").mode, "proxychains")
                    self.assertEqual(proxy.resolve(mode="auto").mode, "env")

    @unittest.skipUnless(os.name == "posix", "POSIX proxy helper")
    def test_invalid_graftcp_never_falls_back(self):
        with patch.object(sys, "platform", "darwin"), self.assertRaisesRegex(Error, "Linux"):
            proxy.resolve(HTTP, "graftcp")
        with patch.object(sys, "platform", "linux"):
            with self.assertRaisesRegex(Error, "graftcp"):
                proxy.resolve(HTTP, "graftcp")
            with patch.dict(os.environ, PANREAD_GRAFTCP="./helper"), self.assertRaises(Error):
                proxy.resolve(HTTP, "graftcp")
            with patch.dict(os.environ, PANREAD_GRAFTCP=str(self.helper)):
                for value in ("auto", "direct", "https://localhost:3111", "http://[::1]:3112"):
                    with self.subTest(value=value), self.assertRaises(Error):
                        proxy.resolve(value, "graftcp")
                with patch.dict(os.environ, NO_PROXY="baidu.com"), self.assertRaises(Error):
                    proxy.resolve(HTTP, "graftcp")

    @unittest.skipUnless(os.name == "posix", "POSIX proxy helper")
    def test_graftcp_uses_one_upstream_and_no_native_proxy(self):
        with (
            patch.object(sys, "platform", "linux"),
            patch.dict(os.environ, PANREAD_GRAFTCP=str(self.helper), HTTPS_PROXY=HTTP),
        ):
            for url, kind in ((HTTP, "http_proxy"), (SOCKS, "socks5")):
                route = proxy.resolve(url, "graftcp")
                cmd = ["/fixture/bdpan", "version", "--json"]
                with route.invocation(cmd) as (argv, opts):
                    self.assertEqual(argv[:2], [str(self.helper), "--config"])
                    self.assertEqual(
                        argv[3:], ["--disable-udp", "--disable-dns", "--ignore-local", "--", *cmd]
                    )
                    conf = Path(argv[2])
                    self.assertEqual(conf.parent, Path(opts["cwd"]))
                    self.assertEqual(conf.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(conf.parent.stat().st_mode & 0o777, 0o700)
                    self.assertEqual(
                        conf.read_text(),
                        f"select_proxy_mode = only_{kind}\n{kind} = 127.0.0.1:{route.endpoint.port}\n",
                    )
                    self.assertFalse(
                        proxy.PROXY_KEYS.intersection(k.lower() for k in opts["env"])
                    )
                    self.assertEqual(opts["env"]["NO_PROXY"], "*")
                    self.assertNotIn("127.0.0.1", repr(argv) + repr(route.public()))
                self.assertFalse(conf.parent.exists())

    @unittest.skipUnless(os.name == "posix", "POSIX proxy helper")
    def test_private_compatibility_config_removed_on_error(self):
        cmd = ["/fixture/cli", "ls", "/example with spaces"]
        with patch.dict(
            os.environ,
            PANREAD_PROXYCHAINS=str(self.helper),
            HTTPS_PROXY=HTTP,
            BDPAN_CONFIG_DIR="private-config",
        ):
            before = os.environ.copy()
            route = proxy.resolve(SOCKS)
            self.assertEqual(route.mode, "proxychains")
            with self.assertRaises(TimeoutError), route.invocation(cmd) as (argv, opts):
                self.assertEqual(argv[:3], [str(self.helper), "-q", "-f"])
                self.assertEqual(argv[4:], cmd)
                file = Path(argv[3])
                self.assertEqual(Path(opts["cwd"]), file.parent)
                self.assertEqual(file.stat().st_mode & 0o777, 0o600)
                self.assertEqual(file.parent.stat().st_mode & 0o777, 0o700)
                self.assertEqual(
                    file.read_text().split("[ProxyList]\n")[1], "socks5 127.0.0.1 32051\n"
                )
                self.assertIn("proxy_dns", file.read_text())
                self.assertEqual(opts["env"]["HTTPS_PROXY"], SOCKS)
                self.assertIn("localnet 127.0.0.1/255.255.255.255", file.read_text())
                self.assertTrue(os.path.isabs(opts["env"]["BDPAN_CONFIG_DIR"]))
                raise TimeoutError
            self.assertEqual(os.environ.copy(), before)
            self.assertFalse(file.parent.exists())

    @unittest.skipUnless(os.name == "posix", "POSIX proxy helper")
    def test_same_adapter_all_commands_and_single_submission(self):
        seen = []

        def child(cmd, **kwargs):
            self.assertNotIn("shell", kwargs)
            self.assertIs(kwargs["stderr"], subprocess.DEVNULL)
            self.assertEqual(cmd[0], str(self.helper))
            self.assertTrue(Path(cmd[3]).read_text().endswith("http 127.0.0.1 31820\n"))
            self.assertEqual(cmd[4], str(Path(sys.executable).resolve()))
            seen.append(cmd[5:-2])
            if cmd[5:7] == ["transfer", "select"]:
                raise subprocess.TimeoutExpired(cmd, 1)
            return subprocess.CompletedProcess(cmd, 0, stdout=b'{"code":0}')

        with (
            patch.dict(os.environ, PANREAD_PROXYCHAINS=str(self.helper)),
            patch("subprocess.run", side_effect=child),
        ):
            provider = bdpan.Bdpan(proxy.resolve(HTTP))
            for command in [
                ("version",),
                ("whoami",),
                ("transfer", "list"),
                ("ls",),
                ("download",),
            ]:
                provider._run(*command)
            with self.assertRaisesRegex(Error, "超时"):
                provider._run("transfer", "select")
        self.assertEqual(len(seen), 6)
        self.assertEqual(seen.count(["transfer", "select"]), 1)


class Diagnostics(unittest.TestCase):
    def test_cli_redacts_bad_proxy_input(self):
        output = io.StringIO()
        with patch.object(proxy, "bypass", return_value=False), redirect_stdout(output):
            result = main(
                [
                    "share",
                    "status",
                    "--proxy",
                    proxy_with_login("http", "localhost:3111"),
                    "--json",
                ]
            )
        self.assertEqual(result, 1)
        self.assertFalse(json.loads(output.getvalue())["ok"])
        for word in ("person", TEST_PASSWORD, "localhost", "3111"):
            self.assertNotIn(word, output.getvalue())

    def test_ambiguous_transfer_errors_are_never_replayed(self):
        for mode, hint in (
            ("direct", "直连"),
            ("env", "环境"),
            ("proxychains", "兼容"),
            ("graftcp", "graftcp"),
        ):
            if os.name == "nt" and mode in proxy.HELPERS:
                continue
            endpoint = proxy.parse_endpoint(HTTP) if mode != "direct" else None
            route = proxy.Route(
                mode, "option", endpoint, sys.executable if mode in proxy.HELPERS else None
            )
            error = json.dumps({"code": 1, "error": "untrusted-link EOF"})
            result = subprocess.CompletedProcess([], 0, stdout=error)
            with (
                patch.dict(os.environ, PANREAD_BDPAN=sys.executable),
                patch.object(bdpan, "_run_process", return_value=result) as call,
                self.assertRaisesRegex(bdpan.NetworkFailure, hint) as problem,
            ):
                bdpan.Bdpan(route)._run("transfer", "select")
            self.assertNotIn("untrusted-link", str(problem.exception))
            call.assert_called_once()

    @unittest.skipUnless(os.name == "posix", "POSIX proxy helper")
    def test_graftcp_failure_is_sanitized_and_not_replayed(self):
        route = proxy.Route("graftcp", "option", proxy.parse_endpoint(HTTP), sys.executable)
        result = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"untrusted-link")
        with (
            patch.dict(os.environ, PANREAD_BDPAN=sys.executable),
            patch.object(subprocess, "run", return_value=result) as call,
            self.assertRaisesRegex(Error, "graftcp") as problem,
        ):
            bdpan.Bdpan(route)._run("transfer", "select")
        self.assertNotIn("untrusted-link", str(problem.exception))
        call.assert_called_once()

    def test_connection_and_auth_failures_are_distinct_and_redacted(self):
        details = [
            ("scene mkdir check: Get [link]: EOF", "网络连接失败"),
            ("网盘容量查询请求失败，请检查网络或稍后重试", "网络连接失败"),
            ("connect: connection refused", "网络连接失败"),
            ("context deadline exceeded", "网络连接失败"),
            ("no such host", "网络连接失败"),
            ("proxyconnect tcp: failed", "代理"),
            ("HTTP 407 Proxy Authentication Required", "认证"),
            ("x509: certificate signed by unknown authority", "证书"),
            ("HTTP 406", "406"),
            ("unknown", "错误码 1"),
        ]
        for detail, match in details:
            error = {"code": 1, "error": "sensitive-share-data " + detail, "data": None}
            result = subprocess.CompletedProcess([], 0, stdout=json.dumps(error))
            with self.subTest(detail=detail), self.assertRaisesRegex(Error, match) as problem:
                bdpan.decode(result)
            self.assertNotIn("sensitive-share-data", str(problem.exception))

    def status(self, quota, *, check=True, logged_in=True):
        replies = [
            {"version": "3.9.0"},
            {"authenticated": logged_in, "has_valid_token": logged_in, "uid": "test-user"},
            quota,
        ]
        params = ["share", "status", "--proxy", HTTP, "--proxy-mode", "env", "--json"]
        if check:
            params.append("--check-network")
        out = io.StringIO()
        with (
            patch.dict(os.environ, PANREAD_BDPAN=sys.executable),
            patch.object(proxy, "bypass", return_value=False),
            patch.object(bdpan.Bdpan, "_run", side_effect=replies) as calls,
            redirect_stdout(out),
            redirect_stderr(io.StringIO()),
        ):
            code = main(params)
        self.assertNotIn("test-user", out.getvalue())
        self.assertNotIn("31820", out.getvalue())
        self.assertNotIn("913104", out.getvalue())
        self.assertNotIn("127.0.0.1", out.getvalue())
        return code, json.loads(out.getvalue()), calls

    def test_status_does_not_check_network_without_flag(self):
        code, data, calls = self.status(None, check=False)
        self.assertEqual(code, 0)
        self.assertFalse(data["network_checked"])
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(data["proxy"], {"mode": "env", "scheme": "http", "source": "option"})

    def test_status_authenticated_quota_and_failure(self):
        code, data, calls = self.status({"code": 0, "data": {"total_bytes": 913104}})
        self.assertEqual(code, 0)
        self.assertTrue(data["network_checked"])
        self.assertEqual(calls.call_args.args, ("quota",))
        for result in (Error("连接失败"), {"code": 0}, None):
            code, data, _ = self.status(result)
            self.assertEqual(code, 1)
            self.assertTrue(data["authenticated"])
            self.assertFalse(data["network_checked"])
            self.assertEqual(data["status"], "failed")
        code, data, calls = self.status(None, logged_in=False)
        self.assertFalse(data["authenticated"])
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(code, 1)
