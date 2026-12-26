"""Plan, compare and verify one cloud mutation at a time."""

import hashlib
import os
import re
import stat
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import approval
from .auth import load_session, session_file
from .core import Error, normalized, printable, relative, within
from .write_api import CHUNK, Writer, block_digest

ACTIONS = ("mkdir", "cp", "mv", "rename", "upload", "rm")
OPERATIONS = {"cp": "copy", "mv": "move", "rename": "rename", "rm": "delete"}


def exact_path(path):
    if not relative(path):
        raise Error("不能对登录根目录执行操作。")
    if any(segment.strip() != segment or segment.endswith(".") for segment in path.split("/")):
        raise Error("请使用没有首尾空格或末尾句点的路径。")
    return path


def parent(path):
    return str(PurePosixPath(path).parent)


def entry_stamp(item):
    return [item.name, item.fid, item.directory, item.size, item.modified, item.digest]


def find(client, path):
    for row in client.entries(parent(path)):
        if row.name == path:
            return row
        if normalized(row.name) == normalized(path):
            raise Error("目录里有名称相近的项目，请核对大小写和字符。")
    return None


def tree_stamp(client, source):
    # Ordinary directory listings include empty folders. A file-only index is
    # insufficient for approving the deletion of an entire tree.
    pending = [source]
    descendants = []
    while pending:
        folder = pending.pop()
        for child in client.entries(folder):
            if parent(child.name) != folder or len(descendants) >= 200000:
                raise Error("目录层级异常或条目过多，请选择较小的目录。")
            descendants.append(child)
            if child.directory:
                pending.append(child.name)
    descendants.sort(key=lambda e: e.name)
    files = [item for item in descendants if not item.directory]
    view = {
        "files": len(files),
        "folders": len(descendants) - len(files),
        "bytes": sum(item.size for item in files),
    }
    stamp = approval.fingerprint([entry_stamp(row) for row in descendants])
    layout = approval.fingerprint(
        [
            [within(source, row.name), row.directory, 0 if row.directory else row.size]
            for row in descendants
        ]
    )
    return view, stamp, layout


def snapshot(handle):
    meta = os.fstat(handle.fileno())
    return [meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns]


def local_file(path, stack):
    f = Path(path).expanduser()
    if f.is_symlink() or not printable(str(f)):
        raise Error("上传源必须是本机普通文件。")
    f = f.resolve(strict=True)
    config = os.environ.get("BDPAN_CONFIG_DIR")
    protected = [session_file().parent, Path.home() / ".bdpan"]
    if config:
        protected.append(Path(config).expanduser().resolve())
    if any(folder in f.parents for folder in protected):
        raise Error("禁止上传本机授权和预览记录。")
    fd = os.open(f, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    meta = os.fstat(fd)
    if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
        os.close(fd)
        raise Error("上传源必须是本机普通文件。")
    handle = stack.enter_context(os.fdopen(fd, "rb"))
    before = snapshot(handle)
    total = hashlib.sha256()
    checksum = hashlib.md5(usedforsecurity=False)
    parts = []
    for data in iter(lambda: handle.read(CHUNK), b""):
        total.update(data)
        checksum.update(data)
        parts.append(block_digest(data))
    if not parts:
        parts.append(block_digest(b""))
    if before != snapshot(handle):
        raise Error("本地文件正在变化，请稍后重试。")
    return (
        handle,
        parts,
        before,
        checksum.hexdigest(),
        {"local": str(f), "bytes": before[2], "sha256": total.hexdigest()},
    )


@dataclass
class Planned:
    view: dict
    details: dict
    handle: object = None
    parts: object = None


def plan(client, action, source, target, recursive, stack):
    """Return a public summary and a private binding to input state."""
    if action not in ACTIONS or (recursive and action != "rm"):
        raise Error("操作或参数不正确。")
    view = {"operation": action, "root": client.session.root}
    details = {
        "view": view,
        "session": approval.fingerprint([client.session.token, client.session.expires]),
    }
    job = Planned(view, details)
    if action == "upload":
        job.handle, job.parts, details["local"], details["md5"], local = local_file(source, stack)
        view.update(local)
    elif action != "mkdir":
        source = exact_path(source)
        item = find(client, source)
        if not item:
            raise Error("未找到源文件或目录。")
        view.update(path=source, type="dir" if item.directory else "file", bytes=item.size)
        details["item"] = entry_stamp(item)
        if item.directory:
            tree, details["contents"], details["layout"] = tree_stamp(client, source)
            if action == "rm" and not recursive and (tree["files"] or tree["folders"]):
                raise Error("删除非空目录需要显式指定 --recursive，并单独确认删除。")
            view.update(tree)
        if action == "rm":
            view.update(recursive=recursive, requires_separate_confirmation=True)
            return job
        if action == "rename":
            if "/" in exact_path(target):
                raise Error("rename 只接受新名称，调整目录请用 mv。")
            target = str(PurePosixPath(source).with_name(target))
        if normalized(target).startswith(normalized(source) + "/"):
            raise Error("目标不能位于源目录内。")
    target = exact_path(target)
    view["target"] = target
    dest = parent(target)
    if dest != ".":
        container = find(client, dest)
        if not container or not container.directory:
            raise Error("请先创建目标的上级目录。")
        details["parent_id"] = container.fid
    if find(client, target):
        raise Error("目标已存在。不会覆盖，也不会自动改名。")
    return job


def perform(client, job):
    v = job.view
    action = v["operation"]
    session = client.session
    writer = Writer(session)
    if action == "mkdir":
        return writer.mkdir(session.absolute(v["target"]))
    if action == "upload":
        if snapshot(job.handle) != job.details["local"]:
            raise Error("上传源已变化。")
        return writer.upload(session.absolute(v["target"]), job.handle, v["bytes"], job.parts)
    return writer.manage(
        OPERATIONS[action],
        session.absolute(v["path"]),
        session.absolute(v["target"]) if "target" in v else None,
    )


def verified(client, job, result):
    v = job.view
    action = v["operation"]
    if action == "rm":
        return find(client, v["path"]) is None
    destination = find(client, v["target"])
    if destination is None:
        return False
    if result.get("path") and result["path"] != client.session.absolute(v["target"]):
        return False
    if result.get("fs_id") and str(result["fs_id"]) != str(destination.fid):
        return False
    if action == "mkdir":
        return destination.directory
    if destination.directory != (v.get("type") == "dir"):
        return False
    if not destination.directory and destination.size != v["bytes"]:
        return False
    if action == "upload":
        if re.fullmatch("[0-9a-fA-F]{32}", destination.digest):
            return destination.digest.lower() == job.details["md5"]
        client.verify_content(destination, v["sha256"])
        return True
    original_digest = job.details["item"][-1]
    if original_digest and destination.digest and original_digest != destination.digest:
        return False
    source = find(client, v["path"])
    if action == "cp":
        if not source or entry_stamp(source) != job.details["item"]:
            return False
    elif source is not None:
        return False
    if destination.directory:
        _, _, layout = tree_stamp(client, destination.name)
        return job.details["layout"] == layout
    return True


def run(client, action, source=None, target=None, *, apply=None, recursive=False):
    """The only caller of perform. An expired, changed or reused ticket never authorizes a POST."""
    with ExitStack() as stack:
        if apply is not None:
            approval.ticket_path(apply)
            if not client.session.allow_write:
                raise Error("当前登录为只读。请本人用 login --allow-write 重新授权后再预览。")
        job = plan(client, action, source, target, recursive, stack)
        if apply is None:
            if not client.session.allow_write:
                return {
                    **job.view,
                    "status": "read_only",
                    "message": "仅预览。执行前请本人重新登录并启用 --allow-write。",
                }
            return {**job.view, **approval.issue(approval.new_id(), job.details)}
        if action == "rm":
            approval.check(apply, job.details)
            try:
                approval.delete_prompt(job.view)
            except (Error, KeyboardInterrupt):
                approval.ticket_path(apply).unlink(missing_ok=True)
                raise
            # The directory may have changed while a human reviewed the request.
            job = plan(client, action, source, target, recursive, stack)
        if load_session() != client.session:
            raise Error("登录状态已变化，请重新预览。")
        approval.check(apply, job.details, consume=True)
        result = perform(client, job)
        if result.get("taskid") not in (None, 0, "0", ""):
            return {
                **job.view,
                "status": "submitted",
                "message": "百度仍在处理，未确认完成。请检查目录，不要重复提交。",
            }
        try:
            for delay in (0, 1, 3):
                if delay:
                    time.sleep(delay)
                if verified(client, job, result):
                    return {**job.view, "status": "verified"}
        except Error:
            pass
        return {
            **job.view,
            "status": "unverified",
            "message": "写入已发送，回读结果未确认。请检查网盘，不要重复提交。",
        }
