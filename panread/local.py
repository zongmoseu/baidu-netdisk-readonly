"""Local files only. Netdisk paths always use POSIX separators, even on Windows."""

import os
import re
import secrets
import shutil
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .core import Error, printable

WINDOWS = os.name == "nt"
if WINDOWS:
    from . import _win32

_DEVICE = re.compile(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]", re.I)


def check_name(name):
    """Check before joining: even a drive-relative name can discard its intended parent."""
    if not name or name in (".", "..") or not printable(name) or "/" in name or "\\" in name:
        raise Error("本机文件名无效。")
    if WINDOWS and (
        name.endswith((" ", "."))
        or any(c in '<>:"|?*' for c in name)
        or _DEVICE.fullmatch(name.partition(".")[0].rstrip(" "))
        or len(name.encode("utf-16-le")) > 510
    ):
        raise Error("名称不适用于 Windows，含保留名称、非法字符、末尾空格或句点，或名称太长。")


def local_path(value):
    path = Path(value).expanduser()
    if not printable(str(path)):
        raise Error("本机路径无效。")
    if WINDOWS:
        if path.anchor and not re.fullmatch(r"[A-Za-z]:\\", path.anchor):
            raise Error("请选择本机磁盘路径，不能使用网络、设备或盘符相对路径。")
        parts = path.parts[1:] if path.anchor else path.parts
        for part in parts:
            if part != "..":
                check_name(part)
        path = Path(os.path.abspath(path))
        if not re.fullmatch(r"[A-Za-z]:\\", path.anchor) or not _win32.local_drive(path.anchor):
            raise Error("请选择可识别的本机磁盘，不能使用映射网络驱动器。")
    return path


def native(path):
    if WINDOWS:
        return Path(_win32.extended(local_path(path)))
    return path


def canonical(path, *, strict=False):
    resolved = native(path).resolve(strict=strict)
    if WINDOWS:
        text = str(resolved)
        if text.startswith("\\\\?\\"):
            text = text[4:]
        if not re.match(r"^[A-Za-z]:\\", text):
            raise Error("请选择本机磁盘上的普通路径。")
        return local_path(text)
    return resolved


def config_dirs():
    home = Path.home()
    result = [home / ".panread", home / ".bdpan", home / ".config" / "bdpan"]
    if os.environ.get("BDPAN_CONFIG_DIR"):
        result.append(Path(os.environ["BDPAN_CONFIG_DIR"]).expanduser())
    for key in ("XDG_CONFIG_HOME", "APPDATA", "LOCALAPPDATA"):
        if os.environ.get(key):
            result.append(Path(os.environ[key]) / "bdpan")
    return result


def outside_config(path):
    for folder in config_dirs():
        if canonical(folder) in (path, *path.parents):
            raise Error("禁止在本机授权、预览或 bdpan 配置目录中上传或下载。")


@contextmanager
def guard_directory(path, *, private=False, parents=False, writable=False):
    """On Windows pin each ancestor without following junctions, including on Python 3.9."""
    if WINDOWS:
        path = local_path(path)
        with ExitStack() as stack:
            current = Path(path.anchor)
            identity = None
            for part in path.parts[1:]:
                current /= part
                try:
                    identity = stack.enter_context(
                        _win32.directory_handle(current, private=private and current == path)
                    )
                except FileNotFoundError:
                    if not parents:
                        raise
                    try:
                        _win32.mkdir(current)
                    except FileExistsError:
                        pass
                    identity = stack.enter_context(_win32.directory_handle(current, private=True))
            if private and identity is None:
                raise Error("不能使用磁盘根目录保存私有记录。")
            if writable:
                # os.access on Windows checks attributes, not the user's directory ACL.
                try:
                    stack.enter_context(_win32.directory_handle(path, create_child=True))
                except PermissionError:
                    raise Error("本机目标目录无权创建子目录。") from None
            yield identity
    else:
        if parents:
            path.mkdir(mode=0o700, exist_ok=True, parents=True)
        meta = path.lstat()
        if not stat.S_ISDIR(meta.st_mode):
            raise Error("本机目标必须是普通目录，不能是符号链接。")
        if private and (meta.st_uid != os.getuid() or meta.st_mode & 0o077):
            raise Error("本机私有目录必须由本人独占，权限应为 700。")
        if writable and not os.access(path, os.W_OK | os.X_OK):
            raise Error("本机目标目录不可写。")
        yield [meta.st_dev, meta.st_ino]


def private_dir(path, *, exist_ok=False):
    if WINDOWS:
        path = local_path(path)
        with guard_directory(path.parent):
            try:
                _win32.mkdir(path)
            except FileExistsError:
                if not exist_ok:
                    raise
    else:
        path.mkdir(mode=0o700, exist_ok=exist_ok)
    with guard_directory(path, private=True) as identity:
        return identity


@contextmanager
def private_temp(parent):
    path = parent / (".panread-" + secrets.token_hex(12))
    private_dir(path)
    try:
        with guard_directory(path, private=True):
            yield path
    finally:
        shutil.rmtree(native(path))


@contextmanager
def regular_file(path, *, private=False, exclusive=False, dir_fd=None):
    """Read only single-link regular files. Exclusive open/lock survives until discard."""
    with ExitStack() as stack:
        if WINDOWS:
            path = local_path(path)
            stack.enter_context(guard_directory(path.parent))
            fd = _win32.read_fd(path, private=private, exclusive=exclusive)
        else:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        stack.callback(os.close, fd)
        if exclusive and not WINDOWS:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
            raise Error("本机文件必须是无其他硬链接的普通文件。")
        if private and not WINDOWS and (meta.st_uid != os.getuid() or meta.st_mode & 0o077):
            raise Error("本机私有文件必须由本人独占，权限应为 600。")
        if not WINDOWS and not os.path.samestat(
            meta, os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
        ):
            raise Error("本机文件已变化，未执行。")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            yield stream


def discard(stream, path):
    """Only for an exclusive regular_file. Mark the actual Windows handle for deletion."""
    if WINDOWS:
        _win32.discard(stream.fileno())
    else:
        if not os.path.samestat(os.fstat(stream.fileno()), path.lstat()):
            raise Error("本机文件已变化，未执行。")
        path.unlink()


def bounded_read(stream, limit):
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise Error("本机记录过大，未读取。")
    return data


def private_read(path, limit):
    with regular_file(path, private=True) as stream:
        return bounded_read(stream, limit)


def publish(source, target, *, dir_fd=None):
    """Same-volume, atomic no-clobber. Never replace or copy onto an existing file."""
    if WINDOWS:
        os.rename(native(source), native(target))  # Windows never replaces on rename.
    elif dir_fd is not None:
        os.link(source, target, dst_dir_fd=dir_fd, follow_symlinks=False)
    else:
        os.link(source, target)


@contextmanager
def new_file(path):
    # The containing directory is private, with an inheritable user-only DACL on Windows.
    with native(path).open("xb") as stream:
        if not WINDOWS:
            os.fchmod(stream.fileno(), 0o600)
        yield stream
        stream.flush()
        os.fsync(stream.fileno())


def write_new(path, data):
    """A crash cannot leave a partial session, plan, or checksum at its final name."""
    with guard_directory(path.parent, private=True):
        tmp = path.with_name(".tmp-" + secrets.token_hex(12))
        with ExitStack() as stack:
            with new_file(tmp) as stream:
                stack.callback(native(tmp).unlink, missing_ok=True)
                stream.write(data)
            publish(tmp, path)
