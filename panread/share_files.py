"""Private checkpoints and no-clobber local output for share downloads."""

import hashlib
import json
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path

from . import approval
from .auth import session_file
from .core import Error, printable, relative


def output_root(folder, code):
    approval.ticket_path(code)
    parent = Path(folder).expanduser()
    if not parent.is_dir() or parent.is_symlink() or not printable(str(parent)):
        raise Error("--out 必须是已存在的本机目录，不能是符号链接。")
    parent = parent.resolve(strict=True)
    if session_file().parent in (parent, *parent.parents):
        raise Error("请勿将分享下载到 Panread 的本机授权目录。")
    if not os.access(parent, os.W_OK | os.X_OK):
        raise Error("本机目标目录不可写。")
    return parent / ("Panread-" + code)


def directory_id(path):
    meta = path.lstat()
    if not stat.S_ISDIR(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_mode & 0o077:
        raise Error("下载目录需要是本人独占的普通目录。")
    return [meta.st_dev, meta.st_ino]


def private_read(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
            or info.st_size > limit
        ):
            raise Error("本机下载记录权限异常。")
        return stream.read(limit)


def write_new(path, data):
    with path.open("xb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


class Checkpoint:
    """Keep only fingerprints, checksums and local file identities outside the download."""

    def __init__(self, code, root, profile):
        self.path = approval.ticket_path(code).parent / ("share-" + code)
        self.root = root
        self.profile = profile

    def binding(self):
        return approval.fingerprint([self.profile, str(self.root), directory_id(self.root)])

    def start(self, manifest, checks):
        self.root.mkdir(mode=0o700)
        self.path.mkdir(mode=0o700)
        state = {"binding": self.binding(), "manifest": manifest, "checks": checks}
        write_new(self.path / "state", json.dumps(state).encode())

    def load(self):
        try:
            directory_id(self.path)
            state = json.loads(private_read(self.path / "state", 8 * 1024**2))
            if state["binding"] != self.binding():
                raise Error("bdpan 登录或下载目录发生变化。请核对账号和 --out 路径。")
            return state["manifest"], state["checks"]
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            raise Error("找不到未完成的本机下载记录。请检查恢复编号和 --out 路径。") from None

    def complete(self):
        # This directory was created by us under a private state directory.
        shutil.rmtree(self.path, ignore_errors=True)


@contextmanager
def folder_fd(root, parts):
    # Resolve children one level at a time so a symlink cannot redirect a resumed download.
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
        yield fd
    finally:
        os.close(fd)


def checksum(directory, name, size, md5):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise Error("本机文件类型或字节数与清单不符。")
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
    if entry.directory:
        with folder_fd(record.root, parts):
            return None
    marker = record.path / approval.fingerprint(path)
    with folder_fd(record.root, parts[:-1]) as parent:
        name = parts[-1]
        try:
            os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not marker.exists():
                raise Error("本机下载目录出现同名文件，未覆盖。")
            digest = checksum(parent, name, entry.size, md5)
            if private_read(marker, 64) != digest.encode("ascii"):
                raise Error("本机已下载的文件有变化，未覆盖。")
            return digest
        if shutil.disk_usage(record.root).free < entry.size:
            raise Error("本机可用空间不足。")
        with tempfile.TemporaryDirectory(dir=record.root.parent) as tmp:
            provider.download(entry.remote, tmp)
            children = list(Path(tmp).iterdir())
            if len(children) != 1 or children[0].is_symlink() or not children[0].is_file():
                raise Error("bdpan 没有返回唯一的普通文件。")
            output = children[0]
            if output.stat().st_nlink != 1:
                raise Error("下载结果的本机链接数量异常。")
            digest = checksum(None, str(output), entry.size, md5)
            output.chmod(0o600)
            if marker.exists():
                if private_read(marker, 64) != digest.encode("ascii"):
                    raise Error("重新下载的文件与先前内容不符，已停止。")
            else:
                write_new(marker, digest.encode("ascii"))
            os.link(output, name, dst_dir_fd=parent, follow_symlinks=False)
        return digest
