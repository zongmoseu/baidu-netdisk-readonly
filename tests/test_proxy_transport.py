"""Optional local proxy helper tests. No Baidu account or internet needed."""

import os
import socket
import socketserver
import sys
import threading
import unittest
from unittest.mock import patch

from panread import proxy
from panread.bdpan import Bdpan

# A reserved, deliberately unresolvable name. Only the local protocol fixture
# responds. It never resolves or opens a connection to the requested destination.
PROBE = """
import json, socket
with socket.create_connection(("panread-probe.invalid", 443), timeout=3) as s:
    s.sendall(b"ping")
    print(json.dumps({"code": 0, "ok": s.recv(4) == b"pong"}))
"""

NATIVE = r"""
import json, os, socket, urllib.parse
proxy = urllib.parse.urlsplit(os.environ["HTTPS_PROXY"])
with socket.create_connection((proxy.hostname, proxy.port), timeout=3) as s:
    s.sendall(b"CONNECT panread-probe.invalid:443 HTTP/1.0\r\n\r\n")
    reply = s.makefile("rb")
    assert b"200" in reply.readline() and reply.readline() == b"\r\n"
    s.sendall(b"ping")
    print(json.dumps({"code": 0, "ok": s.recv(4) == b"pong"}))
"""


class FakeProxy(socketserver.StreamRequestHandler):
    timeout = 4

    def handle(self):
        if self.server.scheme == "http":
            request = self.rfile.readline(200)
            if request.split()[:2] != [b"CONNECT", self.server.target + b":443"]:
                return
            for _ in range(20):
                if self.rfile.readline(300) in (b"", b"\r\n"):
                    break
            self.wfile.write(b"HTTP/1.0 200 Connection established\r\n\r\n")
        else:
            greeting = self.rfile.read(2)
            if not greeting or greeting[0] != 5 or 0 not in self.rfile.read(greeting[1]):
                return
            self.wfile.write(b"\x05\x00")
            request = self.rfile.read(4)
            if request == b"\x05\x01\x00\x03":
                name = self.rfile.read(self.rfile.read(1)[0])
            elif request == b"\x05\x01\x00\x01":
                name = socket.inet_ntoa(self.rfile.read(4)).encode("ascii")
            else:
                return
            if name != self.server.target or int.from_bytes(self.rfile.read(2), "big") != 443:
                return
            self.wfile.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
        if self.rfile.read(4) == b"ping":
            self.server.completed += 1
            self.wfile.write(b"pong")


class TransportFixture(unittest.TestCase):
    mode = "proxychains"
    target = "panread-probe.invalid"

    def verify(self, scheme, child=PROBE):
        _, setting = proxy.HELPERS[self.mode]
        helper = os.environ[setting.replace("PANREAD_", "PANREAD_TEST_")]
        child = child.replace("panread-probe.invalid", self.target)
        with socketserver.ThreadingTCPServer(("127.0.0.1", 0), FakeProxy) as server:
            server.scheme = scheme
            server.target = self.target.encode("ascii")
            server.completed = 0
            thread = threading.Thread(target=server.serve_forever, args=(0.04,), daemon=True)
            thread.start()
            try:
                with (
                    patch.dict(
                        os.environ,
                        PANREAD_BDPAN=sys.executable,
                        **{setting: helper},
                    ),
                    patch.object(proxy, "bypass", return_value=False),
                ):
                    route = proxy.resolve(
                        f"{scheme}://127.0.0.1:{server.server_address[1]}", self.mode
                    )
                    result = Bdpan(route)._run("-I", "-S", "-c", child, timeout=8)
                    self.assertTrue(result["ok"])
                    self.assertEqual(server.completed, 1)
            finally:
                server.shutdown()
                thread.join(2)


@unittest.skipUnless(
    os.environ.get("PANREAD_TEST_PROXYCHAINS"),
    "set PANREAD_TEST_PROXYCHAINS to an absolute proxychains4 path",
)
class LocalTransport(TransportFixture):
    def test_http_connect(self):
        self.verify("http")

    def test_socks5(self):
        self.verify("socks5")

    def test_native_proxy_client_does_not_proxy_twice(self):
        self.verify("http", NATIVE)


@unittest.skipUnless(
    sys.platform == "linux" and os.environ.get("PANREAD_TEST_GRAFTCP"),
    "set PANREAD_TEST_GRAFTCP to a trusted graftcp path inside an offline Linux guest",
)
class LinuxTransport(TransportFixture):
    mode = "graftcp"
    # graftcp works with IPs after local name resolution. A documentation
    # address lets the fixture reject accidental forwarding to another host.
    target = "192.0.2.10"

    def setUp(self):
        if not os.path.isdir("/sys/class/net") or os.listdir("/sys/class/net") != ["lo"]:
            self.skipTest("requires an isolated guest with only a loopback interface")

    def test_graftcp_http(self):
        self.verify("http")

    def test_graftcp_socks5(self):
        self.verify("socks5")
