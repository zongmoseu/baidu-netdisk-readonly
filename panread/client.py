"""High-level scoped reads and atomic, no-clobber local downloads."""

import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import time
from contextlib import closing
from pathlib import Path, PurePosixPath

from .core import Entry, Error, printable, relative, scope
from .transport import Transport

DOCS = {
    ".csv",
    ".doc",
    ".docx",
    ".epub",
    ".key",
    ".md",
    ".odt",
    ".odp",
    ".ods",
    ".pages",
    ".pdf",
    ".ppt",
    ".pptx",
    ".rtf",
    ".tex",
    ".txt",
    ".wps",
    ".xls",
    ".xlsx",
}
READ_LIMIT = 20 * 1024**2


def sha256_arg(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9A-Fa-f]{64}", value):
        raise Error("预期 SHA-256 必须为 64 位十六进制字符串。")
    return value.lower()


class Client:
    def __init__(self, session, transport=None):
        self.session = session
        self.root = scope(session.root)
        self.http = transport or Transport(session.token)

    def probe(self):
        """Verify the chosen directory before saving a credential."""
        obj = self.http.api("list", {"dir": self.root, "limit": 1, "start": 0}, retry=False)
        for row in obj["list"]:
            Entry.parse(row, self.root, self.root, direct=True)

    def entries(self, path=".", *, mode="ls", keyword=None):
        folder = self.session.absolute(path)
        if mode == "search" and (
            not printable(keyword) or not keyword.strip() or len(keyword.encode("utf-8")) > 30
        ):
            raise Error("搜索词应为 1 到 30 个 UTF-8 字节。")
        seen = set()
        start = 0
        for page in range(1, 201):
            if mode == "tree":
                if page > 1:
                    time.sleep(5.5)
                data = self.http.api(
                    "listall", {"path": folder, "recursion": 1, "start": start, "limit": 1000}
                )
            elif mode == "ls":
                data = self.http.api(
                    "list",
                    {"dir": folder, "start": start, "limit": 500, "order": "name", "desc": 0},
                )
            elif mode == "search":
                data = self.http.api(
                    "search",
                    {"dir": folder, "key": keyword, "recursion": 1, "page": page, "num": 100},
                )
            else:
                raise Error("不支持该查询。")
            rows = data["list"]
            before = len(seen)
            for item in rows:
                entry = Entry.parse(item, self.root, folder, direct=(mode == "ls"))
                if entry.name not in seen:
                    seen.add(entry.name)
                    yield entry
            if not rows or len(seen) == before:
                if rows or data.get("has_more") in (True, 1, "1"):
                    raise Error("网盘分页重复或缺失，请缩小目录。")
                return
            if mode == "tree":
                if data.get("has_more") not in (True, 1, "1"):
                    return
                cursor = data.get("cursor")
                if not str(cursor).isdigit() or int(cursor) <= start:
                    raise Error("递归清单分页异常。")
                start = int(cursor)
            elif mode == "ls":
                if len(rows) < 500 and data.get("has_more") not in (True, 1, "1"):
                    return
                start += len(rows)
            elif data.get("has_more") in (False, 0, "0") or (
                len(rows) < 100 and not data.get("has_more")
            ):
                return
        raise Error("清单太大，请选择子目录。")

    def lookup(self, path):
        if not relative(path):
            raise Error("请输入文件路径。")
        parent = str(PurePosixPath(path).parent)
        for entry in self.entries(parent):
            if entry.name == path and not entry.directory:
                return entry
        raise Error("指定目录下未找到该文件。")

    def _metadata(self, entry):
        rows = self.http.api(
            "filemetas", {"fsids": json.dumps([entry.fid]), "dlink": 1, "extra": 1}
        )["list"]
        if len(rows) != 1:
            raise Error("无法确定唯一原件。")
        meta = rows[0]
        current = Entry.parse(meta, self.root, self.root)
        if (
            current.name != entry.name
            or current.fid != entry.fid
            or current.size != entry.size
            or current.directory
            or (current.modified and entry.modified and current.modified != entry.modified)
        ):
            raise Error("文件已变化，请重新读取目录。")
        if not meta.get("dlink"):
            raise Error("该文件未获得下载地址。")
        return meta["dlink"], current.digest or entry.digest

    def _copy(self, entry, output, expected=None):
        if expected is not None:
            expected = sha256_arg(expected)
        link, digest = self._metadata(entry)
        sha = hashlib.sha256()
        # Some responses supply an opaque identifier instead of a hex MD5.
        md5 = (
            hashlib.md5(usedforsecurity=False)
            if re.fullmatch("[0-9a-fA-F]{32}", digest)
            else None
        )
        size = 0
        with closing(self.http.stream(link)) as stream:
            while True:
                block = stream.read(1024 * 1024)
                if not block:
                    break
                size += len(block)
                if size > entry.size:
                    raise Error("下载内容超过原件大小。")
                output.write(block)
                sha.update(block)
                if md5:
                    md5.update(block)
        if size != entry.size:
            raise Error("文件下载不完整。")
        if md5 and md5.hexdigest() != digest.lower():
            raise Error("下载内容与网盘给出的 MD5 不一致。")
        if expected and sha.hexdigest() != expected:
            raise Error("下载内容与预期 SHA-256 不一致。")
        return {
            "bytes": size,
            "sha256": sha.hexdigest(),
            "md5_verified": bool(md5),
            "sha256_verified": expected is not None,
        }

    def read_bytes(self, path):
        item = self.lookup(path)
        if item.size > READ_LIMIT:
            raise Error("原件超过 20 MiB，请用 get 下载后在本机解析。")
        data = io.BytesIO()
        result = self._copy(item, data)
        return data.getvalue(), result

    def verify_content(self, entry, expected):
        """Stream without keeping a second local copy if cloud metadata has no checksum."""
        with open(os.devnull, "wb") as sink:
            self._copy(entry, sink, expected)

    def get(self, path, output_dir, expected=None):
        relative(path)
        if expected is not None:
            sha256_arg(expected)
        folder = Path(output_dir).expanduser()
        if not printable(str(folder)) or folder.is_symlink():
            raise Error("请选择本地普通目录。")
        item = self.lookup(path)
        target = folder / item.filename
        if target.is_symlink() or target.exists():
            raise Error("本地同名文件已存在，未覆盖。")
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if shutil.disk_usage(folder).free < item.size + 64 * 1024**2:
            raise Error("本地可用空间不足。")
        with tempfile.TemporaryDirectory(dir=folder, prefix=".panread-") as temp:
            partial = Path(temp) / "data"
            with partial.open("xb") as out:
                os.fchmod(out.fileno(), 0o600)
                result = self._copy(item, out, expected)
                out.flush()
                os.fsync(out.fileno())
            try:
                # link fails atomically if another process won the race.
                os.link(partial, target)
            except FileExistsError:
                raise Error("同名目标已出现，未覆盖。") from None
            except OSError:
                raise Error("无法安全保存文件，请改用支持硬链接的本地磁盘。") from None
        return {"path": path, "file": str(target), **result}
