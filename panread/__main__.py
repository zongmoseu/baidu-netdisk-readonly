"""Command-line interface for Panread."""

import argparse
import json
import sys
from datetime import datetime, timezone
from itertools import islice
from pathlib import PurePosixPath

from . import __version__, auth, local, operations, proxy, share
from .client import DOCS, Client
from .core import Error
from .extract import check_format, extract

FAILURE_STATES = {"unverified", "failed", "login_required"}


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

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
    p = Parser(
        prog="panread", description="查询网盘、下载分享、预览正文。默认只读，可单独授权管理。"
    )
    p.add_argument("--version", action="version", version="%(prog)s " + __version__)
    sub = p.add_subparsers(dest="command", required=True)
    login = sub.add_parser("login", help="在浏览器中连接一个网盘子目录")
    login.add_argument(
        "--allow-write",
        action="store_true",
        help="允许在本次登录目录中预览后执行管理操作，仍需网页勾选",
    )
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
    links = sub.add_parser("share", help="通过官方 bdpan 查看分享或先转存再下载")
    actions = links.add_subparsers(dest="action", required=True)
    share_status = actions.add_parser("status", help="检查官方 bdpan 版本及登录状态，不读取分享")
    share_status.add_argument(
        "--check-network",
        action="store_true",
        help="用只读容量查询检查连接，不显示容量或列出文件",
    )
    listing = actions.add_parser("list", help="只列出分享内容")
    download = actions.add_parser("download", help="预览选中文件，确认后转存到网盘并下载到电脑")
    resume = actions.add_parser("resume", help="检查已提交任务并补齐本机文件，不会重复转存")
    resume.add_argument("resume_id", help="之前提交的恢复编号")
    for command in (listing, download):
        command.add_argument(
            "link", nargs="?", default="-", help="分享链接或整段消息。省略或 - 表示从标准输入读取"
        )
        command.add_argument("--folder", default=".", help="进入分享内的子目录")
        command.add_argument("--ask-code", action="store_true", help="单独在本机输入提取码")
    selection = download.add_mutually_exclusive_group()
    selection.add_argument(
        "--pick", action="append", help="按当前层的一项完整名称选择，可重复使用"
    )
    selection.add_argument("--all", action="store_true", help="选择当前层的全部内容，包括子目录")
    download.add_argument("--apply", metavar="PLAN_ID", help="确认转存并下载，保留网盘副本")
    for command in (download, resume):
        command.add_argument(
            "--out", required=True, help="已存在的本机文件夹，结果放入独立子目录"
        )
    for command in (share_status, listing, download, resume):
        command.add_argument(
            "--proxy",
            metavar="URL|auto|direct",
            help="自动检测、直连或指定 HTTP / SOCKS5 地址。请勿在参数中写口令",
        )
        command.add_argument(
            "--proxy-mode",
            choices=proxy.MODES,
            help="auto 自动选择，env 使用环境变量。Windows 仅支持 auto 和 env。proxychains 使用 proxychains4，graftcp 仅限 Linux 并需显式启用",
        )
        commands.append(command)
    for name, label in [
        ("mkdir", "新建一个目录"),
        ("cp", "复制到完整目标路径"),
        ("mv", "移动到完整目标路径"),
        ("rename", "在原目录内重命名"),
        ("upload", "上传本机文件"),
        ("rm", "删除单个目标，必须单独确认"),
    ]:
        change = sub.add_parser(name, help=label, description=label + "。默认先预览。")
        if name != "mkdir":
            change.add_argument(
                "source", help="本地文件路径" if name == "upload" else "网盘相对路径"
            )
        if name != "rm":
            change.add_argument(
                "target", help="新名称" if name == "rename" else "完整的网盘相对目标路径"
            )
        else:
            change.add_argument(
                "--recursive", action="store_true", help="允许选择非空目录，删除仍需本人确认"
            )
        change.add_argument("--apply", metavar="PLAN_ID", help="使用本次预览的一次性编号执行")
        commands.append(change)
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
        auth.login(args.root, args.hours, args.port, allow_write=args.allow_write)
        return None
    if kind == "logout":
        auth.logout()
        return {"logged_out": True}
    if kind == "share":
        return share.run(args)
    session = auth.load_session()
    client = Client(session)
    if kind in operations.ACTIONS:
        return operations.run(
            client,
            kind,
            getattr(args, "source", None),
            getattr(args, "target", None),
            apply=args.apply,
            recursive=getattr(args, "recursive", False),
        )
    if kind == "status":
        client.probe()
        return {
            "root": session.root,
            "allow_write": session.allow_write,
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
        print(
            json.dumps(
                {"ok": output.get("status") not in FAILURE_STATES, **output},
                ensure_ascii=False,
            )
        )
    elif "status" in output:
        print(json.dumps(output, ensure_ascii=False, indent=2))
        if output.get("plan_id"):
            print(
                "核对上面内容后，在相同命令后追加 --apply "
                + output["plan_id"]
                + " 执行。编号仅一次有效，10 分钟后过期。"
            )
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
        mode = "管理" if output["allow_write"] else "只读"
        print(f"已连接 {output['root']}（{mode}），本机授权最晚到 {output['expires_at']}。")
    else:
        print("已清除本机授权。百度侧如需解绑，请另到官方授权管理页面操作。")


def fail(message, machine):
    if machine:
        print(json.dumps({"ok": False, "error": message}, ensure_ascii=False))
    else:
        print("panread: " + message, file=sys.stderr)
    return 1


def main(argv=None):
    if local.WINDOWS and argv is None:
        # Consoles have a Unicode API. Pipes and redirected files default to an ANSI
        # code page on Windows, which can corrupt JSON or fail on non-BMP characters.
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure") and not stream.isatty():
                stream.reconfigure(encoding="utf-8")
    argv = sys.argv[1:] if argv is None else argv
    machine = "--json" in argv
    try:
        args = parser().parse_args(argv)
        result = execute(args)
        emit(result, machine)
        return 1 if result and result.get("status") in FAILURE_STATES else 0
    except Error as error:
        return fail(str(error), machine)
    except share.Interrupted as interrupted:
        emit(interrupted.report, machine)
        return 130
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 1
    except Exception:  # noqa: BLE001 - redact unexpected failures at the UI boundary
        # No tracebacks, server text, credential URLs, or signed download links.
        return fail("操作未完成。请检查网络、授权有效期、本地路径和磁盘权限。", machine)


if __name__ == "__main__":
    sys.exit(main())
