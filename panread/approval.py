"""Bind a short-lived, single-use preview to the exact requested operation."""

import hashlib
import html
import json
import os
import re
import secrets
import stat
import sys
import time
from http.server import BaseHTTPRequestHandler
from pathlib import PurePosixPath
from urllib.parse import parse_qs

from .auth import LocalServer, session_file
from .core import Error

LIFETIME = 600
IDENTIFIER = re.compile(r"[0-9a-f]{24}")


def fingerprint(value):
    serialized = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode()).hexdigest()


def ticket_path(code):
    if not isinstance(code, str) or not IDENTIFIER.fullmatch(code):
        raise Error("预览编号无效，请重新预览。")
    return session_file().parent / ("plan-" + code)


def new_id():
    return secrets.token_hex(12)


def issue(code, details):
    """Only the fingerprint and expiration time are kept, never source links or tokens."""
    path = ticket_path(code)
    now = int(time.time())
    for old in path.parent.glob("plan-*"):
        if IDENTIFIER.fullmatch(old.name[5:]):
            try:
                if old.lstat().st_mtime < now - LIFETIME - 60:
                    old.unlink()
            except OSError:
                pass
    expires = now + LIFETIME
    with path.open("x", encoding="ascii") as handle:
        os.fchmod(handle.fileno(), 0o600)
        json.dump({"expires": expires, "digest": fingerprint(details)}, handle)
    return {"status": "preview", "plan_id": code, "expires_at_unix": expires}


def check(code, details, *, consume=False):
    path = ticket_path(code)
    # State is POSIX-only. Import after ticket_path enforces that boundary.
    import fcntl

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if consume:
                # Hold the lock through unlink. An already-open descriptor may outlive
                # the directory entry, so verify the inode again under the lock.
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
                or info.st_size > 256
                or info.st_nlink != 1
                or not os.path.samestat(info, path.lstat())
            ):
                raise Error("无法安全读取本机预览记录。")
            value = json.loads(os.read(fd, 256))
            now = time.time()
            if not now < value["expires"] <= now + LIFETIME + 1:
                raise Error("预览编号已过期，请重新预览。")
            if not secrets.compare_digest(value["digest"], fingerprint(details)):
                raise Error("登录、参数、文件或目录已变化，未执行。")
            if consume:
                path.unlink()
        finally:
            os.close(fd)
    except (OSError, ValueError, KeyError, TypeError):
        raise Error("找不到有效的本机预览记录，编号可能已使用。") from None


def delete_prompt(summary):
    name = PurePosixPath(summary["path"]).name
    display = json.dumps(summary, ensure_ascii=False, indent=2)
    if sys.stdin.isatty() and sys.stderr.isatty():
        print("将删除以下网盘内容。请本人核对，不能保证能恢复。", file=sys.stderr)
        print(display, file=sys.stderr)
        print("输入目标的完整名称以删除，回车取消。", file=sys.stderr, flush=True)
        confirmed = sys.stdin.readline().rstrip("\r\n") == name
    else:
        confirmed = confirm_in_browser(display, name)
    if not confirmed:
        raise Error("删除未获单独确认，未调用删除接口。")


def confirm_in_browser(display, name):
    """For non-interactive agent runs, a person must approve on this computer."""
    with confirmation_server(display, name) as server:
        print(
            f"请本人打开 {server.origin}/ 核对删除目标。五分钟未确认将取消。",
            file=sys.stderr,
            flush=True,
        )
        deadline = time.monotonic() + 300
        while server.decision is None and time.monotonic() < deadline:
            server.handle_request()
        return server.decision is True


def confirmation_server(display, name):
    nonce = secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, status, page=""):
            content = page.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; form-action 'self'; base-uri 'none'; "
                "frame-ancestors 'none'; style-src 'unsafe-inline'",
            )
            self.end_headers()
            self.wfile.write(content)

        def local(self):
            return self.headers.get_all("Host") == [self.server.address]

        def do_GET(self):
            if not self.local() or self.path != "/":
                return self.send(404)
            self.send(
                200,
                f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
            <title>Panread · 单独确认删除</title>
            <style>body{{font:17px/1.65 system-ui;max-width:38rem;margin:4rem auto;padding:1rem}}
            pre{{background:#f1f4f6;white-space:pre-wrap;overflow-wrap:anywhere;padding:1rem}}
            input,button{{font:inherit;padding:.45rem .7rem}}input{{width:90%}}
            h1,button[value=delete]{{color:#a02217}}</style>
            <h1>确认删除网盘内容</h1>
            <p>请核对目录和目标。此操作可能无法恢复。</p><pre>{html.escape(display)}</pre>
            <form action="/confirm" method="post" autocomplete="off">
            <input type="hidden" name="nonce" value="{nonce}">
            <label>输入目标的完整名称，不含上级路径<input name="name"></label>
            <p><button name="action" value="cancel">取消</button>
            <button name="action" value="delete">确认本次删除</button></p></form></html>""",
            )

        def do_POST(self):
            if (
                self.path != "/confirm"
                or not self.local()
                or self.headers.get_all("Origin") != [self.server.origin]
                or self.headers.get_content_type() != "application/x-www-form-urlencoded"
                or self.server.decision is not None
            ):
                return self.send(403)
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 1 <= length <= 16384:
                    return self.send(400)
                form = parse_qs(self.rfile.read(length).decode(), max_num_fields=3)
            except ValueError:
                return self.send(400)
            if form.get("nonce") != [nonce]:
                return self.send(403)
            self.server.decision = form.get("action") == ["delete"] and form.get("name") == [name]
            self.send(
                200, "已确认。请在终端查看最终执行结果。" if self.server.decision else "已取消。"
            )

    server = LocalServer(("127.0.0.1", 0), Handler)
    server.address = f"127.0.0.1:{server.server_port}"
    server.origin = "http://" + server.address
    server.decision = None
    server.timeout = 1
    return server
