"""Command-line interface for Panread."""

import argparse
import json
import sys
from datetime import datetime, timezone
from itertools import islice
from pathlib import PurePosixPath

from . import __version__, auth
from .client import DOCS, Client
from .core import Error
from .extract import check_format, extract


class Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse otherwise echoes unknown arguments (possibly pasted authorization data).
        raise Error("参数不正确。请用 --help 查看命令格式。")


def bounded(low, high):
    def convert(value):
        result = int(value)
        if not low <= result <= high:
            raise argparse.ArgumentTypeError("参数超出范围")
        return result

    return convert


def parser():
    p = Parser(prog="panread", description="从百度网盘指定目录只读查询，预览文字或下载原件。")
    p.add_argument("--version", action="version", version="%(prog)s " + __version__)
    sub = p.add_subparsers(dest="command", required=True)
    login = sub.add_parser("login", help="在浏览器中连接一个网盘子目录")
    login.add_argument("--root", required=True, help="网盘绝对路径，例如 /示例资料")
    login.add_argument(
        "--hours", default=8, type=bounded(1, 720), help="本机最长保留时长（默认 8 小时）"
    )
    login.add_argument(
        "--port", default=0, type=bounded(1024, 65535), help="本机端口，默认自动分配"
    )
    status = sub.add_parser("status", help="确认目录是否可访问")
    logout = sub.add_parser("logout", help="只清除本机的授权文件")
    commands = [status, logout]
    for name, label in [("ls", "列目录"), ("tree", "递归列目录"), ("search", "按文件名搜索")]:
        q = sub.add_parser(name, help=label)
        if name == "search":
            q.add_argument("keyword", help="文件名关键词，至多 30 个 UTF-8 字节")
        q.add_argument("path", nargs="?", default=".", help="相对于登录目录的路径")
        q.add_argument("--docs", action="store_true", help="只返回常见文档")
        q.add_argument(
            "--limit",
            type=bounded(0, 200000),
            default=100,
            help="默认 100 条，0 表示不设输出上限",
        )
        commands.append(q)
    read = sub.add_parser("read", help="预览 TXT、Markdown、Word 或 PowerPoint 正文")
    read.add_argument("path", help="文件相对路径")
    read.add_argument(
        "--offset", type=bounded(0, 100000000), default=0, help="起始字符位置，默认 0"
    )
    read.add_argument(
        "--max-chars", type=bounded(1, 1000000), default=12000, help="最多输出字符数，默认 12000"
    )
    get = sub.add_parser("get", help="只下载一份原件到电脑，不覆盖同名文件")
    get.add_argument("path", help="文件相对路径")
    get.add_argument("--out", required=True, help="本地目标文件夹")
    get.add_argument("--expect-sha256", help="可选的预期 SHA-256，校验失败时不保留文件")
    for cmd in commands + [read, get]:
        cmd.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    return p


def query(client, args):
    rows = client.entries(args.path, mode=args.command, keyword=getattr(args, "keyword", None))
    if args.docs:
        rows = (
            e for e in rows if not e.directory and PurePosixPath(e.name).suffix.lower() in DOCS
        )
    batch = list(islice(rows, args.limit + 1)) if args.limit else list(rows)
    truncated = bool(args.limit and len(batch) > args.limit)
    if truncated:
        batch.pop()
    return {"items": [item.public() for item in batch], "truncated": truncated}


def execute(args):
    kind = args.command
    if kind == "login":
        auth.login(args.root, args.hours, args.port)
        return None
    if kind == "logout":
        auth.logout()
        return {"logged_out": True}
    session = auth.load_session()
    client = Client(session)
    if kind == "status":
        client.probe()
        return {
            "root": session.root,
            "expires_at": datetime.fromtimestamp(session.expires, timezone.utc).isoformat(),
        }
    if kind == "get":
        return client.get(args.path, args.out, args.expect_sha256)
    if kind == "read":
        check_format(args.path)
        data, info = client.read_bytes(args.path)
        content = extract(args.path, data)
        end = args.offset + args.max_chars
        return {
            "path": args.path,
            **info,
            "format": "text-preview",
            "text": content[args.offset : end],
            "characters": len(content),
            "offset": args.offset,
            "next_offset": end if end < len(content) else None,
        }
    return query(client, args)


def emit(output, machine):
    if output is None:
        return
    if machine:
        print(json.dumps({"ok": True, **output}, ensure_ascii=False))
    elif "items" in output:
        for item in output["items"]:
            label = "目录" if item["type"] == "dir" else str(item["bytes"]) + " B"
            print(label + "\t" + item["path"])
        if output["truncated"]:
            print("还有更多条目。请缩小范围或调整 --limit。", file=sys.stderr)
    elif "text" in output:
        print(output["text"])
        if output["next_offset"] is not None:
            print(f"继续预览可用 --offset {output['next_offset']}", file=sys.stderr)
    elif "file" in output:
        print(f"{output['file']}　{output['bytes']} B\nSHA-256  {output['sha256']}")
    elif "root" in output:
        print(f"已连接 {output['root']}，本机授权最晚到 {output['expires_at']}。")
    else:
        print("已清除本机授权。百度侧如需解绑，请另到官方授权管理页面操作。")


def fail(message, machine):
    if machine:
        print(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
    else:
        print("panread: " + message, file=sys.stderr)
    return 1


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    machine = "--json" in argv
    try:
        args = parser().parse_args(argv)
        emit(execute(args), machine)
        return 0
    except Error as error:
        return fail(str(error), machine)
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 1
    except Exception:  # noqa: BLE001 - redact unexpected failures at the UI boundary
        # No tracebacks, server text, credential URLs, or signed download links.
        return fail("操作未完成。请检查网络、授权有效期、本地路径和磁盘权限。", machine)


if __name__ == "__main__":
    sys.exit(main())
