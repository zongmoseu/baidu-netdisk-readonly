"""Windows proxy parsing and end-to-end TLS setup against local, non-forwarding proxies."""

import json
import os
import secrets
import socket
import socketserver
import ssl
import threading
import time
import unittest
from unittest.mock import patch
from urllib import request

from panread import local, proxy, transport
from panread.core import Error, Session
from panread.write_api import Writer


class SystemSettings(unittest.TestCase):
    def setUp(self):
        for mock in (
            patch.dict(os.environ, {"NO_PROXY": "localhost"}, clear=True),
            patch.object(local, "WINDOWS", True),
            patch.object(proxy, "windows_settings", return_value=("", "", False)),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def test_manual_system_settings_even_with_only_no_proxy(self):
        for setting, url in (
            ("127.0.0.1:10901", "http://127.0.0.1:10901"),
            ("http=one:12; HTTPS= two:34 ;socks=three:55", "http://two:34"),
            ("socks=localhost:2233", "socks5://localhost:2233"),
            ("socks=socks://[::1]:4567", "socks5://[::1]:4567"),
            ("https=https://proxy.invalid:1234", "https://proxy.invalid:1234"),
            ("http=proxy.invalid:8080", "http://proxy.invalid:8080"),
        ):
            with self.subTest(setting=setting):
                proxy.windows_settings.return_value = (setting, "localhost;<local>", False)
                route = proxy.resolve()
                self.assertEqual(route.mode, "env")
                self.assertEqual(route.source, "system")
                self.assertEqual(route.endpoint.url, url)
                self.assertNotIn(url, str(route.public()) + repr(route))

    def test_precedence_and_child_environment(self):
        proxy.windows_settings.return_value = ("system:80", "<local>", False)
        os.environ.update(HTTPS_PROXY="env:80", ALL_PROXY="unused:12", PANREAD_PROXY="custom:80")
        self.assertEqual(proxy.resolve().source, "panread")
        self.assertEqual(proxy.resolve("auto").endpoint.url, "http://env:80")
        before = os.environ.copy()
        with proxy.resolve("explicit:8080").invocation(["app"]) as (cmd, opts):
            self.assertEqual(cmd, ["app"])
            env = opts["env"]
            for key in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
                self.assertEqual(env[key], "http://explicit:8080")
                self.assertNotIn(key.lower(), env)
            self.assertNotIn("PANREAD_PROXY", env)
        with proxy.resolve("direct").invocation(["app"]) as (_, opts):
            self.assertEqual(opts["env"]["NO_PROXY"], "*")
            self.assertTrue(proxy.PROXY_KEYS.isdisjoint(k.lower() for k in opts["env"]))
        self.assertEqual(before, os.environ.copy())

    def test_system_exceptions_apply_to_inherited_and_explicit_routes(self):
        for pattern in (
            "*.BAIDU.COM",
            ".baidu.com",
            "pan.baidu.com:443",
            "https://pan.baidu.com/",
            "d.pcs.baidu.com",
            "*.baidupcs.com",
            "p?n.baidu.com",
            "*",
        ):
            with self.subTest(pattern=pattern), patch.dict(os.environ, HTTPS_PROXY="env:80"):
                proxy.windows_settings.return_value = (
                    "system:80",
                    "foo;<local>;" + pattern,
                    False,
                )
                self.assertEqual(proxy.resolve().source, "bypass")
                self.assertEqual(proxy.resolve("direct").mode, "direct")
                with self.assertRaisesRegex(Error, "免代理"):
                    proxy.resolve("explicit:3128")
        for pattern in ("pan.baidu.com:80", "<local>", "pan.baidu.com.invalid", "127.*"):
            proxy.windows_settings.return_value = ("local:80", pattern, False)
            self.assertEqual(proxy.resolve().source, "system")

    def test_no_silent_fallback_for_bad_config_or_unsupported_helpers(self):
        for value in ("https=secret.invalid:999999", "http=;", "https=secret;https=secret"):
            proxy.windows_settings.return_value = (value, "", False)
            with self.assertRaises(Error) as caught:
                proxy.resolve()
            self.assertNotIn("secret", str(caught.exception))
        proxy.windows_settings.return_value = ("", "", True)
        with self.assertRaisesRegex(Error, "PAC"):
            proxy.resolve()
        self.assertEqual(proxy.resolve("direct").mode, "direct")
        self.assertEqual(proxy.resolve("127.0.0.1:8888").mode, "env")
        with patch.object(proxy, "helper_path") as helper:
            for mode in proxy.HELPERS:
                with self.assertRaisesRegex(Error, "Windows"):
                    proxy.resolve("localhost:8080", mode)
            helper.assert_not_called()

    def test_credentials_never_in_diagnostics(self):
        password = secrets.token_hex(12)
        proxy.windows_settings.return_value = (
            f"person:{password}@server.invalid:5443",
            "",
            False,
        )
        route = proxy.resolve()
        self.assertTrue(route.endpoint.authenticated)
        with route.invocation(["app"]) as (cmd, _):
            report = repr(route) + repr(cmd) + json.dumps(route.public())
        for part in ("person", password, "server.invalid", "5443"):
            self.assertNotIn(part, report)


class Handshake(socketserver.StreamRequestHandler):
    """Return a successful CONNECT response, capture the TLS hello, then stop."""

    timeout = 4

    def handle(self):
        if self.server.scheme == "http":
            if self.rfile.readline(512).split()[:2] != [b"CONNECT", b"pan.baidu.com:443"]:
                return
            for _ in range(20):
                if self.rfile.readline(512) in (b"", b"\r\n"):
                    break
            self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        else:
            if self.rfile.read(3) != b"\x05\x01\x00":
                return
            self.wfile.write(b"\x05\x00")
            if self.rfile.read(5) != b"\x05\x01\x00\x03\x0d":
                return
            if self.rfile.read(15) != b"pan.baidu.com\x01\xbb":
                return
            self.wfile.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
        header = self.rfile.read(5)
        if header[:1] == b"\x16":
            self.server.hellos.append(self.rfile.read(int.from_bytes(header[3:], "big")))


class ScopedRequests(unittest.TestCase):
    def verify(self, scheme):
        connect = socket.create_connection
        with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handshake) as server:
            server.scheme = scheme
            server.hellos = []
            thread = threading.Thread(target=server.serve_forever, args=(0.04,), daemon=True)
            thread.start()
            endpoint = f"{scheme}://127.0.0.1:{server.server_address[1]}"

            def loopback(address, *args, **kwargs):
                self.assertEqual(address, server.server_address)
                return connect(address, 3)

            try:
                with (
                    patch.object(local, "WINDOWS", True),
                    patch.object(proxy, "windows_settings", return_value=(endpoint, "", False)),
                    patch.dict(os.environ, PANREAD_PROXY="direct", PANREAD_PROXY_MODE="graftcp"),
                    patch.object(
                        request, "getproxies_environment", return_value={"no": "localhost"}
                    ),
                    patch.object(request, "proxy_bypass", return_value=False),
                    patch.object(socket, "create_connection", side_effect=loopback) as calls,
                ):
                    session = Session(
                        "/测试", "local-fake-credential", int(time.time()) + 200, True
                    )
                    reader = transport.Transport(session.token)
                    handler = next(
                        h
                        for h in reader._opener.handlers
                        if isinstance(h, transport.WindowsHTTPS)
                    )
                    self.assertTrue(handler._context.check_hostname)
                    self.assertEqual(handler._context.verify_mode, ssl.CERT_REQUIRED)
                    with self.assertRaises(Error):
                        reader.api("list", {"dir": session.root}, retry=False)
                    with self.assertRaises(Error):
                        Writer(session).mkdir("/测试/新建")
                    self.assertEqual(calls.call_count, 2)
            finally:
                server.shutdown()
                thread.join(2)
            self.assertEqual(len(server.hellos), 2)
            for hello in server.hellos:
                self.assertIn(b"pan.baidu.com", hello)
                self.assertNotIn(session.token.encode(), hello)

    def test_scoped_get_and_post_http_connect(self):
        self.verify("http")

    def test_scoped_get_and_post_socks5(self):
        self.verify("socks5")

    def test_exceptions_are_per_host_for_scoped_downloads(self):
        for exclusion in ("*.baidupcs.com", "download.baidupcs.com:443"):
            with (
                patch.object(
                    proxy, "windows_settings", return_value=("system:8080", exclusion, False)
                ),
                patch.object(request, "getproxies_environment", return_value={"no": "localhost"}),
                patch.object(request.HTTPSHandler, "https_open"),
                patch.object(request, "proxy_bypass", return_value=False),
            ):
                handler = transport.WindowsHTTPS()
                direct = request.Request("https://download.baidupcs.com/synthetic")
                handler.https_open(direct)
                self.assertEqual(direct.host, "download.baidupcs.com")
                proxied = request.Request("https://pan.baidu.com/synthetic")
                handler.https_open(proxied)
                self.assertEqual(proxied.host, "system:8080")
