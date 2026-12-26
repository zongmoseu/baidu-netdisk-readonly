"""Download selected Baidu shares via an explicitly approved bdpan transfer."""

import getpass
import os
import re
import shutil
import sys
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

from . import approval, local, proxy
from .bdpan import APP, DISPLAY, MAX_ITEMS, Bdpan, Rejected
from .core import Error, relative
from .share_files import Checkpoint, output_root, save_one

URL = re.compile(
    r"(?<![a-zA-Z0-9_/=])https?://(?:pan|yun)\.baidu\.com/[a-zA-Z0-9_./?!%&=+#~-]+", re.I
)
CODE = re.compile(r"(?:提取码|提取碼|密码|密碼|pwd)(?:\s*[:：]\s*|\s+)([a-zA-Z0-9]+)", re.I)


def parse_link(text, supplied=""):
    if len(text) > 65536:
        raise Error("分享消息太长。请只粘贴一条链接和对应的提取码。")
    links = URL.findall(text)
    if len(links) != 1:
        raise Error("请一次粘贴一条百度网盘的 /s/ 分享链接，可附带提取码。")
    url = urlsplit(links[0].rstrip(".!"))
    if not re.fullmatch(r"/s/[A-Za-z0-9_-]{3,160}/?", url.path):
        raise Error("仅支持百度网盘 /s/ 格式的分享链接。")
    try:
        query = parse_qs(url.query, keep_blank_values=True, max_num_fields=30)
    except ValueError:
        raise Error("分享参数过多。") from None
    codes = set(CODE.findall(text) + query.get("pwd", []))
    if supplied:
        codes.add(supplied)
    if len(codes) > 1 or any(not re.fullmatch("[a-zA-Z0-9]{4}", c) for c in codes):
        raise Error("提取码不一致或格式有误，请核对四位数字或字母。")
    # Never pass arbitrary tracking parameters or other pasted text to the subprocess.
    return (
        "https://pan.baidu.com" + url.path.rstrip("/") + ("?pwd=" + codes.pop() if codes else "")
    )


def read_link(value, ask_code=False):
    if value == "-":
        if sys.stdin.isatty():
            value = getpass.getpass("请粘贴单行分享消息并按回车（输入隐藏）：")
        elif local.WINDOWS and hasattr(sys.stdin, "buffer"):
            raw = sys.stdin.buffer.read(4 * 65536 + 4)
            if len(raw) > 4 * 65536 + 2:
                raise Error("分享消息太长。")
            try:
                if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
                    value = raw.decode("utf-16")
                else:
                    value = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                try:
                    value = raw.decode("gb18030")
                except UnicodeDecodeError:
                    raise Error("分享消息编码无效。请使用 UTF-8。") from None
        else:
            value = sys.stdin.read(65537)
    supplied = getpass.getpass("提取码（输入隐藏）：") if ask_code else ""
    return parse_link(value, supplied)


def browse(provider, link, folder):
    path = relative(folder)
    parent = ""
    for part in path.split("/") if path else ():
        matches = [i for i in provider.listing(link, parent) if i.directory and i.name == part]
        if len(matches) != 1:
            raise Error("分享中未找到指定子目录。请用 share list 核对名称。")
        parent = matches[0].remote
    return list(provider.listing(link, parent))


def choose(entries, pick, all_items):
    if not entries:
        raise Error("分享目录为空。")
    if not pick:
        return entries if all_items or len(entries) == 1 else []
    chosen = set(pick)
    found = [item for item in entries if item.name in chosen]
    if len(found) != len(chosen) or len(chosen) != len(pick):
        raise Error("文件选择重复或未找到，请用 --pick 指定当前目录中的完整名称。")
    return found


def inventory(provider, link, items):
    result = {}
    seen = set()
    waiting = [("", items)]
    while waiting:
        prefix, group = waiting.pop()
        for entry in group:
            local.check_name(entry.name)
            name = relative(prefix + entry.name)
            if name in result or entry.remote in seen or name.count("/") > 64:
                raise Error("分享目录重复或层级过深，请缩小范围。")
            if len(result) >= MAX_ITEMS:
                raise Error("分享太大，请选择更小的目录。")
            result[name] = entry
            seen.add(entry.remote)
            if entry.directory:
                waiting.append((name + "/", provider.listing(link, entry.remote)))
    return dict(sorted(result.items()))


def manifest(entries):
    # Destination ids and parent paths differ from those in the source share.
    return approval.fingerprint(
        [[path, row.directory, row.size] for path, row in entries.items()]
    )


def totals(entries):
    files = [e for e in entries.values() if not e.directory]
    return {
        "files": len(files),
        "folders": len(entries) - len(files),
        "bytes": sum(e.size for e in files),
    }


def places(root):
    return {"local_dir": str(root), "cloud_copy": DISPLAY + root.name, "keeps_cloud_copy": True}


def pending(record, code, message, *, submitted=False):
    return {
        "status": "submitted" if submitted else "unverified",
        "resume_id": code,
        **places(record.root),
        "message": message + " 请核对网盘，用 share resume 和相同的 --out 继续，勿重复转存。",
    }


class Interrupted(KeyboardInterrupt):
    """An interrupt after a recoverable checkpoint has been established."""

    def __init__(self, record, code):
        self.report = pending(record, code, "任务已中断，结果未确认。")


@contextmanager
def active_download(record, code, manifest=None, checks=None):
    with record.locked(manifest, checks) as state:
        try:
            yield state
        except KeyboardInterrupt:
            raise Interrupted(record, code) from None


def fetch(provider, record, code, expected, checks):
    stage = APP + record.root.name
    results = []
    try:
        entries = inventory(provider, None, provider.listing(None, stage))
        if manifest(entries) != expected:
            return pending(record, code, "转存目录与清单不一致，可能仍在处理中。")
        for path, item in entries.items():
            source_md5 = checks.get(approval.fingerprint(path))
            if source_md5 and item.md5 and source_md5 != item.md5:
                raise Error("转存结果与原分享的 MD5 不一致。")
            md5 = source_md5 or item.md5
            digest = save_one(provider, record, path, item, md5)
            row = {**item.public(), "path": path}
            if digest:
                row.update(sha256=digest, md5_verified=bool(md5))
            results.append(row)
    except (Error, OSError) as exc:
        message = str(exc) if isinstance(exc, Error) else "本机目录或文件无法安全写入。"
        return {**pending(record, code, message), "completed": len(results)}
    record.complete()
    return {"status": "verified", **places(record.root), **totals(entries), "items": results}


def plan_download(provider, profile, link, entries, folder, pick, all_items, out, apply):
    selected = choose(entries, pick, all_items)
    if not selected:
        if apply is not None:
            raise Error("分享选择已变化，请重新预览。")
        return {
            "status": "choose",
            "items": [e.public() for e in entries],
            "message": "请选择 --pick 名称（可重复），需要整层内容可指定 --all。",
        }
    code = approval.new_id() if apply is None else apply
    root = output_root(out, code)
    if os.path.lexists(local.native(root)):
        raise Error("本机目标已存在，未转存。若之前已提交，请用 share resume。")
    entries = inventory(provider, link, selected)
    counts = totals(entries)
    if shutil.disk_usage(local.native(root.parent)).free < counts["bytes"]:
        raise Error("本机可用空间不足，未转存。")
    view = {
        "operation": "share_download",
        "folder": folder,
        "selected": [e.public() for e in selected],
        **counts,
        **places(root),
        "message": "将通过当前 bdpan 账号先转存再下载。网盘会保留副本，下载完不会自动删除。",
    }
    parent = local.native(root.parent).stat()
    details = {
        "view": view,
        "profile": profile,
        "link": link,
        "local_parent": [parent.st_dev, parent.st_ino],
        "choice": [pick, all_items],
        "source": [[p, e.remote, e.fid, e.size, e.directory, e.md5] for p, e in entries.items()],
    }
    if apply is None:
        return {**view, **approval.issue(code, details)}
    if provider.profile() != profile:
        raise Error("bdpan 登录状态已变化，请重新预览。")
    checks = {approval.fingerprint(path): item.md5 for path, item in entries.items() if item.md5}
    expected = manifest(entries)
    record = Checkpoint(code, root, profile)
    with local.guard_directory(root.parent, writable=True):
        if not os.path.samestat(parent, local.native(root.parent).stat()):
            raise Error("本机下载目录已变化，请重新预览。")
        approval.check(code, details, consume=True)
        with active_download(record, code, expected, checks):
            try:
                submitted, task = provider.transfer(
                    link, [e.fid for e in selected], APP + root.name
                )
            except Rejected as exc:
                record.complete()
                failure = {"status": "failed", "message": str(exc)}
            except Error as exc:
                return pending(record, code, str(exc))
            else:
                if submitted:
                    report = pending(record, code, "转存已提交，尚未确认完成。", submitted=True)
                    if task:
                        report["task_id"] = task
                    return report
                return fetch(provider, record, code, expected, checks)
        try:
            local.native(root).rmdir()
        except OSError:
            pass
        return failure


def run(args):
    route = proxy.resolve(args.proxy, args.proxy_mode)
    if args.action == "status":
        return Bdpan(route).status(args.check_network)
    if args.action == "resume":
        root = output_root(args.out, args.resume_id)
        provider = Bdpan(route)
        record = Checkpoint(args.resume_id, root, provider.profile())
        with active_download(record, args.resume_id) as (expected, checks):
            return fetch(provider, record, args.resume_id, expected, checks)
    if getattr(args, "apply", None) is not None:
        approval.ticket_path(args.apply)
    link = read_link(args.link, args.ask_code)
    provider = Bdpan(route)
    profile = provider.profile()
    entries = browse(provider, link, args.folder)
    if args.action == "list":
        return {"items": [i.public() for i in entries], "truncated": False}
    return plan_download(
        provider, profile, link, entries, args.folder, args.pick, args.all, args.out, args.apply
    )
