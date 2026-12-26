"""Local authorization for a single user. Credentials never go in argv or logs."""

import base64
import html
import json
import re
import secrets
import socket
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib import parse

from . import local
from .client import Client
from .core import Error, Session, scope

# Use Baidu's current instructions. This project distributes no application key.
INSTRUCTIONS = "https://github.com/baidu-netdisk/mcp/blob/main/README.md#21-发起授权请求"
TOKEN = re.compile(r"[A-Za-z0-9._~+\-]{15,1024}")
WINDOW_SECONDS = 10 * 60


def session_file():
    folder = Path.home() / ".panread"
    local.private_dir(folder, exist_ok=True)
    return folder / "session.json"


def encode_session(data):
    payload = json.dumps(data).encode()
    if local.WINDOWS:
        from ._win32 import dpapi

        protected = base64.b64encode(dpapi(payload)).decode("ascii")
        return json.dumps({"dpapi_v1": protected}).encode()
    return payload


def load_session():
    path = session_file()
    try:
        value = json.loads(local.private_read(path, 16384))
        if local.WINDOWS:
            from ._win32 import dpapi

            # No plaintext fallback. Protect the root, lifetime and write grant together.
            value = json.loads(
                dpapi(base64.b64decode(value["dpapi_v1"], validate=True), decrypt=True)
            )
        session = Session(
            scope(value["root"]),
            value["token"],
            int(value["expires"]),
            value.get("allow_write") is True,
        )
        if not TOKEN.fullmatch(session.token):
            raise ValueError
    except FileNotFoundError:
        raise Error("尚未连接。请由账号持有人在本机运行 login。") from None
    except OSError:
        raise Error("无法安全访问本机授权文件。") from None
    except (KeyError, ValueError, TypeError, RecursionError, OverflowError):
        raise Error("本机授权格式不正确，请先 logout 再登录。") from None
    if session.expires <= time.time() + 30:
        raise Error("本机授权已过期，请运行 logout 后重新登录。")
    return session


def save_new(session):
    path = session_file()
    data = {
        "root": session.root,
        "token": session.token,
        "expires": session.expires,
        "allow_write": session.allow_write,
    }
    try:
        local.write_new(path, encode_session(data))
    except FileExistsError:
        raise Error("已有授权文件。换账号或目录前，请先运行 logout。") from None


def logout():
    path = session_file()
    try:
        with local.regular_file(path, private=True, exclusive=True) as stream:
            local.discard(stream, path)
    except FileNotFoundError:
        pass
    except OSError:
        raise Error("本机授权文件正被使用或无法安全删除，未操作。") from None


def parse_result(value, root, hours):
    """Read the browser result entirely in memory. Never return the raw URL."""
    try:
        resp = parse.urlsplit(value.strip())
        if (
            resp.scheme != "https"
            or resp.netloc.lower() != "openapi.baidu.com"
            or not resp.path.startswith("/oauth/2.0/")
            or not (1 <= hours <= 720)
        ):
            raise ValueError
        fields = parse.parse_qs(resp.fragment or resp.query, max_num_fields=40)
        (token,) = fields["access_token"]
        (expiry,) = fields.get("expires_in", ["3600"])
        seconds = min(hours * 3600, int(expiry))
        if seconds < 60 or not TOKEN.fullmatch(token):
            raise ValueError
        return Session(scope(root), token, int(time.time()) + seconds)
    except (KeyError, ValueError, TypeError, UnicodeError, AttributeError):
        raise Error("请复制百度官方授权成功页地址，确认权限已授予且尚未过期。") from None


def page(root, hours, nonce, notice="", done=False, *, allow_write=False):
    mode = "管理模式" if allow_write else "只读模式"
    storage = (
        "使用当前 Windows 用户的 DPAPI 加密后写入 ~/.panread/session.json"
        if local.WINDOWS
        else "以明文写入 ~/.panread/session.json（权限 600）"
    )
    consent = (
        '<p><label><input type="checkbox" name="allow_write" value="yes" required>'
        "允许在这个目录新增、上传、复制、移动、重命名和删除。每次操作均需预览，删除另行确认。</label></p>"
        if allow_write
        else ""
    )
    form = (
        ""
        if done
        else f"""
    <p>{mode}，本机最多保留授权 {hours} 小时。百度授权范围可能更大。
    本机目录限制不约束其他程序。仅在可信个人设备上使用。</p>
    <ol>
    <li>打开<a href="{INSTRUCTIONS}" target="_blank" rel="noreferrer noopener">百度官方 MCP 说明</a>，
    在个人用户的「发起授权请求」一节进入百度授权页。核对应用、账号和权限后再决定是否同意。</li>
    <li>在百度授权成功页复制地址栏中的完整地址，回到此页。不要将地址发给 AI、聊天或工单。</li>
    </ol>
    <form action="/finish" method="post" autocomplete="off">
    <input type="hidden" name="state" value="{nonce}">
    <label for="result">百度授权成功页的完整地址</label>
    <input id="result" name="result" type="password" autocomplete="new-password"
      placeholder="仅粘贴到本机，内容会隐藏" maxlength="6500" required>
    {consent}
    <button type="submit">核对目录并连接</button>
    </form>
    <small>本机将验证目录并把授权凭据{storage}，
    仅限当前系统用户读取。请勿让浏览器保存表单。授权由百度提供，个人体验入口可能变更。</small>"""
    )
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Panread · 本机授权</title>
    <style>
    body{{margin:0;background:#f4f6f7;color:#172f3b;font:16px/1.75 system-ui,sans-serif}}
    main{{max-width:37rem;background:white;margin:5vh auto;padding:2rem;border-radius:16px}}
    h1{{font-size:1.7rem;margin:.3rem 0}} ol{{padding-left:1.35rem}} li{{margin:.6rem 0}}
    a,strong{{color:#00634f}} code{{overflow-wrap:anywhere}} small{{color:#455762}}
    input[type=password],button{{box-sizing:border-box;display:block;width:100%;font:inherit;
      border-radius:8px;padding:.5rem .8rem;border:1px solid #98b0b6;margin:.3rem 0 1rem}}
    button{{background:#00634f;color:white;cursor:pointer}} [role=status]{{color:#814413}}
    </style><main><strong>Panread · 仅限本机</strong><h1>{"目录已连接" if done else "连接百度网盘"}</h1>
    <p>{mode}　<code>{html.escape(root)}</code></p><p role="status">{html.escape(notice)}</p>
    {form}</main></html>""".encode()


class LocalServer(HTTPServer):
    allow_reuse_address = not local.WINDOWS

    def server_bind(self):
        if local.WINDOWS:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        # A broken connection must not log request details.
        pass

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        return connection, address

    @staticmethod
    def discard_form(handler):
        # Winsock may reset a connection closed with unread POST data, losing the
        # 403 response. Discard a bounded body without ever parsing or logging it.
        if local.WINDOWS:
            try:
                length = int(handler.headers.get("Content-Length", "0"))
                if 0 < length <= 24000:
                    handler.connection.settimeout(0.25)
                    handler.rfile.read(length)
            except (ValueError, OSError):
                pass


def make_server(root, hours, port=0, *, allow_write=False):
    root = scope(root)
    nonce = secrets.token_urlsafe(32)

    def render(notice="", done=False):
        return page(root, hours, nonce, notice, done, allow_write=allow_write)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status=200, content=b""):
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
                "base-uri 'none'; frame-ancestors 'none'",
            )
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def correct_host(self):
            return self.headers.get_all("Host") == [self.server.address]

        def do_GET(self):
            if self.path != "/" or not self.correct_host():
                return self.reply(404)
            self.reply(content=render())

        def do_POST(self):
            if (
                self.path != "/finish"
                or not self.correct_host()
                or self.headers.get_all("Origin") != [self.server.origin]
                or self.headers.get_content_type() != "application/x-www-form-urlencoded"
                or len(self.headers.get_all("Content-Length", [])) != 1
                or "Transfer-Encoding" in self.headers
                or self.server.finished
            ):
                self.server.discard_form(self)
                return self.reply(403)
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 1 <= length <= 24000:
                    return self.reply(400)
                form = parse.parse_qs(self.rfile.read(length).decode(), max_num_fields=3)
            except (ValueError, UnicodeError):
                return self.reply(400)
            if form.get("state") != [nonce] or len(form.get("result", [])) != 1:
                return self.reply(403)
            try:
                if allow_write and form.get("allow_write") != ["yes"]:
                    raise Error("开启管理模式需要本人勾选确认。")
                session = replace(
                    parse_result(form["result"][0], root, hours), allow_write=allow_write
                )
                Client(session).probe()
                save_new(session)
            except Error as exc:
                return self.reply(400, render(str(exc)))
            except Exception:  # noqa: BLE001 - redact unexpected failures at the UI boundary
                return self.reply(400, render("连接未完成，请检查网络和本机权限。"))
            self.server.finished = True
            self.reply(content=render("可关闭两页。请复制普通文字替换剪贴板内容。", True))

    server = LocalServer(("127.0.0.1", port), Handler)
    server.address = f"127.0.0.1:{server.server_port}"
    server.origin = "http://" + server.address
    server.finished = False
    server.timeout = 1
    return server


def login(root, hours=8, port=0, *, allow_write=False):
    if local.native(session_file()).exists():
        raise Error("本机已有授权记录，请先运行 status 或 logout。")
    with make_server(root, hours, port, allow_write=allow_write) as server:
        print(f"请在本机浏览器打开 {server.origin}/ （10 分钟内有效）", flush=True)
        start = time.monotonic()
        while not server.finished and time.monotonic() - start < WINDOW_SECONDS:
            server.handle_request()
        if not server.finished:
            raise Error("授权页已超时关闭。")
    print("目录已连接。")
