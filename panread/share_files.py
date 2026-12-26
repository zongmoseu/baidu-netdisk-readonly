"""Private checkpoints and no-clobber local output for share downloads."""

import hashlib
import json
import os
import re
import shutil
from contextlib import ExitStack, contextmanager

from . import approval, local
from .core import Error, relative


def output_root(folder, code):
    approval.ticket_path(code)
    parent = local.local_path(folder)
    try:
        with local.guard_directory(parent, writable=True):
            parent = local.canonical(parent, strict=True)
            local.outside_config(parent)
    except OSError:
        raise Error("--out 必须是已存在的本机普通目录。") from None
    return parent / ("Panread-" + code)


class Checkpoint:
    """Bind the account, directory identity and manifest. Never persist share links."""

    def __init__(self, code, root, profile):
        self.path = approval.ticket_path(code).parent / ("share-" + code)
        self.root = root
        self.profile = profile
        self.finished = False

    @contextmanager
    def locked(self, manifest=None, checks=None):
        """Hold the same state file from before transfer through verification or interruption."""
        state_file = self.path / "state"
        with ExitStack() as stack:
            try:
                if manifest is not None:
                    local.private_dir(self.root)
                    local.private_dir(self.path)
                identity = stack.enter_context(local.guard_directory(self.root, private=True))
                stack.enter_context(local.guard_directory(self.path, private=True))
                binding = approval.fingerprint([self.profile, str(self.root), identity])
                if manifest is not None:
                    state = {"binding": binding, "manifest": manifest, "checks": checks}
                    local.write_new(state_file, json.dumps(state).encode())
                stream = stack.enter_context(
                    local.regular_file(state_file, private=True, exclusive=True)
                )
                state = json.loads(local.bounded_read(stream, 8 * 1024**2))
                if state["binding"] != binding:
                    raise Error("bdpan 登录或下载目录发生变化。请核对账号和 --out 路径。")
                expected, digests = state["manifest"], state["checks"]
                if not isinstance(digests, dict) or not re.fullmatch("[0-9a-f]{64}", expected):
                    raise ValueError
                if any(
                    not re.fullmatch("[0-9a-f]{64}", k) or not re.fullmatch("[0-9a-f]{32}", v)
                    for k, v in digests.items()
                ):
                    raise ValueError
            except (OSError, KeyError, TypeError, ValueError, RecursionError):
                raise Error(
                    "无法打开下载记录。请检查编号、--out、目录权限，或确认任务没有在其他进程中运行。"
                ) from None
            yield expected, digests
            if self.finished:
                local.discard(stream, state_file)
        if self.finished:
            # No other caller can lock the deleted state. Leave unexpected files alone.
            try:
                with local.guard_directory(self.path, private=True):
                    for file in local.native(self.path).iterdir():
                        if re.fullmatch("[0-9a-f]{64}", file.name):
                            file.unlink()
                local.native(self.path).rmdir()
            except OSError:
                pass

    def complete(self):
        self.finished = True


@contextmanager
def folder(root, parts):
    # Keep all Windows ancestors pinned until publication. On POSIX retain the dir_fd
    # walk so neither path lookup nor publication can follow a replaced child.
    if local.WINDOWS:
        from . import _win32

        with ExitStack() as stack:
            parent = root
            for name in parts:
                parent /= name
                try:
                    _win32.mkdir(parent)
                except FileExistsError:
                    pass
                stack.enter_context(_win32.directory_handle(parent, private=True))
                if local.native(parent).resolve(strict=True).name != name:
                    raise Error("本机目录名称与清单不一致，已停止。")
            yield parent, None
        return
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in parts:
            try:
                os.mkdir(name, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            child = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        yield None, fd
    finally:
        os.close(fd)


def checksum(path, size, md5, *, dir_fd=None, incoming=False):
    with local.regular_file(path, private=local.WINDOWS or not incoming, dir_fd=dir_fd) as stream:
        info = os.fstat(stream.fileno())
        if info.st_size != size:
            raise Error("本机文件字节数与清单不符。")
        if incoming and not local.WINDOWS:
            os.fchmod(stream.fileno(), 0o600)
        digest = hashlib.sha256()
        check = hashlib.md5(usedforsecurity=False) if md5 else None
        for block in iter(lambda: stream.read(1024**2), b""):
            digest.update(block)
            if check:
                check.update(block)
        if check and check.hexdigest() != md5:
            raise Error("下载内容与网盘提供的 MD5 不符。")
        return digest.hexdigest()


def save_one(provider, record, path, entry, md5):
    parts = relative(path).split("/")
    for name in parts:
        local.check_name(name)
    if entry.directory:
        with folder(record.root, parts):
            return None
    marker = record.path / approval.fingerprint(path)
    with folder(record.root, parts[:-1]) as (parent, fd):
        name = parts[-1]
        target = parent / name if parent else name
        try:
            os.stat(local.native(target), dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not local.native(marker).exists():
                raise Error("本机下载目录出现同名文件，未覆盖。")
            digest = checksum(target, entry.size, md5, dir_fd=fd)
            if local.private_read(marker, 64) != digest.encode("ascii"):
                raise Error("本机已下载的文件有变化，未覆盖。")
            return digest
        if shutil.disk_usage(local.native(record.root)).free < entry.size:
            raise Error("本机可用空间不足。")
        with local.private_temp(record.root.parent) as tmp:
            provider.download(entry.remote, str(tmp))
            children = list(local.native(tmp).iterdir())
            if len(children) != 1:
                raise Error("bdpan 没有返回唯一的普通文件。")
            local.check_name(children[0].name)
            output = tmp / children[0].name
            digest = checksum(output, entry.size, md5, incoming=True)
            if local.native(marker).exists():
                if local.private_read(marker, 64) != digest.encode("ascii"):
                    raise Error("重新下载的文件与先前内容不符，已停止。")
            else:
                local.write_new(marker, digest.encode("ascii"))
            local.publish(output, target, dir_fd=fd)
        return digest
