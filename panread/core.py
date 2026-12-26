"""Input validation and the local directory boundary."""

import unicodedata
from dataclasses import dataclass, field
from pathlib import PurePosixPath


class Error(Exception):
    """Safe to display. Never put remote payloads or credentials here."""


def normalized(name):
    return unicodedata.normalize("NFC", name).casefold()


def printable(value):
    """Reject terminal control characters, bidi overrides and ambiguous filenames."""
    return isinstance(value, str) and not any(
        unicodedata.category(c) in ("Cc", "Cs")
        or unicodedata.bidirectional(c)
        in ("LRE", "RLE", "LRO", "RLO", "PDF", "LRI", "RLI", "FSI", "PDI")
        or c in "\u2028\u2029"
        for c in value
    )


def relative(path):
    if path == ".":
        return ""
    if (
        not printable(path)
        or "\\" in path
        or any(part in ("", ".", "..") for part in path.split("/"))
    ):
        raise Error("路径必须相对于登录目录，不能含空段、反斜杠或上级目录。")
    return path


def scope(path):
    if not isinstance(path, str) or not path.startswith("/") or path in ("/", "/."):
        raise Error("请指定一个绝对路径的网盘子目录，例如 /示例资料。")
    return "/" + relative(path[1:])


def within(folder, path):
    """Check the path at a component boundary, without decoding literal percent signs."""
    if not isinstance(path, str) or not path.startswith(folder + "/"):
        raise Error("网盘返回了目录范围外的结果。")
    tail = relative(path[len(folder) + 1 :])
    if not tail:
        raise Error("无效的网盘文件路径。")
    return tail


@dataclass(frozen=True)
class Session:
    root: str
    token: str = field(repr=False)
    expires: int = 0
    allow_write: bool = False

    def absolute(self, path):
        base = scope(self.root)
        tail = relative(path)
        return base + "/" + tail if tail else base


@dataclass(frozen=True)
class Entry:
    name: str
    size: int
    directory: bool
    fid: int = field(repr=False)
    modified: int = 0
    digest: str = field(default="", repr=False)

    @classmethod
    def parse(cls, item, root, folder, direct=False):
        try:
            path = item["path"]
            tail = within(folder, path)
            if direct and "/" in tail:
                raise Error("目录结果层级不符。")
            name = within(root, path)
            size = int(item["size"])
            fid = int(item["fs_id"])
            modified = int(item.get("server_mtime") or 0)
            directory = int(item["isdir"])
            if directory not in (0, 1) or size < 0 or fid <= 0:
                raise ValueError
            return cls(name, size, bool(directory), fid, modified, str(item.get("md5") or ""))
        except (KeyError, ValueError, TypeError, OverflowError):
            raise Error("网盘返回的条目不完整。") from None

    def public(self):
        return {
            "path": self.name,
            "type": "dir" if self.directory else "file",
            "bytes": self.size,
            "mtime": self.modified,
        }

    @property
    def filename(self):
        return PurePosixPath(self.name).name
