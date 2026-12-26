"""Restricted adapter for the optional official bdpan command-line program."""

import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

from . import local, proxy
from .approval import fingerprint
from .core import Error, normalized, relative

APP = "/apps/bdpan/"
DISPLAY = "我的应用数据/bdpan/"
MAX_ITEMS = 50000
BAD_FORMAT = "无法识别 bdpan 的 JSON 响应。请检查官方 CLI 的版本。"


class Rejected(Error):
    """Baidu explicitly refused this selection before any transfer."""


class NetworkFailure(Error):
    """Only sanitized text may reach the caller."""


@dataclass(frozen=True)
class Item:
    name: str
    remote: str = field(repr=False)
    fid: str = field(repr=False)
    directory: bool
    size: int
    md5: str = field(repr=False, default="")

    def public(self):
        return {
            "path": self.name,
            "type": "dir" if self.directory else "file",
            "bytes": self.size,
        }


def item(row, parent="", *, staged=False):
    if not isinstance(row, dict):
        raise Error(BAD_FORMAT)
    path = row.get("path") or row.get("remote_path")
    if staged and isinstance(path, str) and path.startswith(DISPLAY):
        path = APP + path[len(DISPLAY) :]
    name = row.get("server_filename") or row.get("name") or row.get("filename")
    if not path and name and parent and isinstance(name, str):
        path = parent + "/" + name
    if not isinstance(path, str) or not path.startswith("/") or not relative(path[1:]):
        raise Error("分享条目的路径无效。")
    folder, _, actual = path.rpartition("/")
    if (parent and parent != folder) or (name and actual != name) or actual.strip() != actual:
        raise Error("分享条目与所在目录不匹配。")
    directory = row.get("isdir", row.get("is_dir", row.get("type")))
    if directory in (True, 1, "1", "dir", "folder", "directory", "true"):
        directory = True
    elif directory in (False, 0, "0", "file", "false"):
        directory = False
    else:
        raise Error(BAD_FORMAT)
    size = str(0 if directory else row.get("size", row.get("bytes")))
    fid = str(row.get("fs_id", row.get("fsid", "")))
    if not re.fullmatch(r"[0-9]{1,20}", size) or (
        not staged and not re.fullmatch(r"[0-9]{1,24}", fid)
    ):
        raise Error(BAD_FORMAT)
    md5 = str(row.get("md5", "")).lower()
    if not re.fullmatch(r"[0-9a-f]{32}", md5):
        md5 = ""
    return Item(actual, path, fid, directory, int(size), md5)


def network_error(obj):
    """Classify Baidu's code=1 wrapper without ever reflecting its error text."""
    parts = [p for p in (obj, obj.get("data"), obj.get("error")) if isinstance(p, dict)]
    if any(
        str(p.get(key, 0)) not in ("0", "1")
        for p in parts
        for key in ("code", "errno", "error_code")
    ):
        return
    if not any(
        str(p.get("code")) == "1"
        or p.get("success") is False
        or p.get("status") in ("failed", "error")
        or p.get("error")
        for p in parts
    ):
        return
    text = " ".join(
        str(p[k])[-1500:]
        for p in parts
        for k in ("error", "message", "errmsg", "error_msg", "msg")
        if isinstance(p.get(k), str)
    ).lower()
    if "http 406" in text:
        raise Error("百度分享验证返回 HTTP 406。已停止，请稍后核对，勿重复提交。")
    if any(key in text for key in ("certificate", "x509:", "tls: failed")):
        raise Error("bdpan 的 TLS 证书验证失败。请检查可信网络与系统证书。")
    if any(key in text for key in ("proxy authentication", "http 407", "proxyconnect tcp")):
        raise Error("bdpan 无法连接代理或需要代理认证。请检查地址与代理配置。")
    if re.search(
        r"\beof\b|connection (refused|reset)|i/o timeout|deadline exceeded|"
        r"no such host|network is unreachable|tls handshake timeout|dial tcp|"
        r"connectex:|wsarecv:|wsasend:|actively refused|forcibly closed|"
        r"network unreachable|连接超时|网络不可达|检查网络|网络连接失败|网络异常",
        text,
    ):
        raise NetworkFailure("bdpan 网络连接失败。")


def decode(result):
    # Suppress stdout, stderr, arguments and returned links even on errors.
    try:
        try:
            obj = json.loads(result.stdout)
        except UnicodeDecodeError:
            if not local.WINDOWS:
                raise
            obj = json.loads(result.stdout.decode("gb18030"))
    except (ValueError, RecursionError):
        raise Error("bdpan 未返回可用的 JSON。请检查登录、网络和 CLI 版本。") from None
    if isinstance(obj, dict):
        network_error(obj)
        for part in (obj, obj.get("data"), obj.get("error")):
            if not isinstance(part, dict):
                continue
            for k in ("errno", "code", "error_code"):
                code = str(part.get(k, 0))
                if code == "0":
                    continue
                if code == "13003":
                    raise Rejected("分享需要正确的提取码。请连同提取码一起粘贴。")
                if code == "13004":
                    raise Rejected("分享已失效、被取消或不存在。")
                if code in ("13061", "13041"):
                    raise Rejected("分享所选项目已失效或不匹配，请重新查询。")
                if code in ("13072", "13073"):
                    raise Rejected("超出百度单次转存数量限制。请改用 --pick 选择部分文件。")
                if code in ("406", "13071", "13070"):
                    raise Error("分享验证或转存状态暂不可用。请先在百度网盘核对结果。")
                if not re.fullmatch(r"-?[0-9]{1,8}", code):
                    code = "未知"
                raise Error(f"bdpan 请求被拒绝（错误码 {code}），请检查登录、分享和授权。")
            if part.get("success") is False or part.get("status") in (
                "error",
                "failed",
                "pending_auth",
                "auth_required",
            ):
                raise Error("bdpan 未完成操作。请检查登录或分享权限。")
    if result.returncode or not isinstance(obj, (list, dict)):
        raise Error("bdpan 未成功退出。请检查登录、权限、网络和 CLI 版本。")
    return obj


def unwrap(obj):
    return obj.get("data", obj) if isinstance(obj, dict) else obj


def rows(obj, limit):
    data = unwrap(obj)
    items = data
    if isinstance(data, dict):
        items = next((data[k] for k in ("items", "list", "files") if k in data), None)
    if not isinstance(items, list):
        raise Error(BAD_FORMAT)
    more = len(items) >= limit
    for container in (data, obj):
        if isinstance(container, dict) and "has_more" in container:
            more = container["has_more"]
            if more not in (True, False, "1", "0", "true", "false"):
                raise Error(BAD_FORMAT)
            more = more in (True, "1", "true")
            break
    return items, more


def executable_path():
    explicit = os.environ.get("PANREAD_BDPAN")
    if not local.WINDOWS:
        return explicit or shutil.which("bdpan")
    # Never ask the Windows shell, PATHEXT or implicit current-directory search.
    # Even a .cmd/.bat passed to subprocess without shell=True can invoke cmd.exe.
    paths = (
        [Path(explicit)]
        if explicit
        else [Path(field.strip('"')) / "bdpan.exe" for field in os.get_exec_path()]
    )
    for path in paths:
        if not path.is_absolute() or path.suffix.lower() != ".exe":
            continue
        try:
            path = local.local_path(path)
            with local.guard_directory(path.parent):
                if not explicit and local.native(path.parent).samefile(local.native(Path.cwd())):
                    continue
                info = local.native(path).lstat()
                if (
                    stat.S_ISREG(info.st_mode)
                    and not info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
                ):
                    return str(local.canonical(path, strict=True))
        except (OSError, Error, RuntimeError, ValueError):
            continue
    raise Error("请将 PANREAD_BDPAN 设为可信的 bdpan.exe 绝对路径，或将其目录加入 PATH。")


def _run_process(argv, *, timeout, **options):
    """An interrupted Windows child must exit before its output directory is removed."""
    if (
        not local.WINDOWS
        or threading.current_thread() is not threading.main_thread()
        or signal.getsignal(signal.SIGINT) is not signal.default_int_handler
    ):
        return subprocess.run(argv, timeout=timeout, check=False, **options)

    # Ctrl+C can arrive after CreateProcessW succeeds but before Popen returns.
    # Raising inside that window loses the handle, leaving bdpan free to write
    # to the old temporary path after cleanup. Defer only until we own the child.
    interrupted = False

    def defer_interrupt(signum, frame):
        nonlocal interrupted
        interrupted = True

    previous = signal.signal(signal.SIGINT, defer_interrupt)
    try:
        with subprocess.Popen(argv, **options) as child:
            try:
                signal.signal(signal.SIGINT, previous)
                if interrupted:
                    raise KeyboardInterrupt
                stdout, stderr = child.communicate(timeout=timeout)
            except BaseException:
                # A second Ctrl+C must not interrupt the wait for the writer to exit.
                signal.signal(signal.SIGINT, defer_interrupt)
                child.kill()
                child.wait()
                raise
            return subprocess.CompletedProcess(argv, child.returncode, stdout, stderr)
    finally:
        signal.signal(signal.SIGINT, previous)


class Bdpan:
    def __init__(self, route=None):
        executable = executable_path()
        if not executable or not os.path.isabs(executable):
            raise Error(
                "分享功能需要百度官方 bdpan。请安装后登录，或将 PANREAD_BDPAN 设为其绝对路径。"
            )
        path = Path(executable)
        if not local.native(path).is_file() or not os.access(local.native(path), os.X_OK):
            raise Error("找不到可执行的官方 bdpan。")
        self.executable = str(local.canonical(path, strict=True))
        self.route = route or proxy.resolve()
        self._version = None

    def _run(self, *args, timeout=90):
        command = [self.executable, *args, "--json", "--no-check-update"]
        if local.WINDOWS and len(subprocess.list2cmdline(command).encode("utf-16-le")) >= 65534:
            raise Rejected("命令超出 Windows 长度限制，请减少选中的项目或缩短路径。")
        try:
            with self.route.invocation(command) as (argv, options):
                if local.WINDOWS:
                    # Pass lpApplicationName explicitly. Parsing it from the command
                    # line still imposes MAX_PATH, even with an extended path prefix.
                    options["executable"] = str(local.native(self.executable))
                result = _run_process(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=timeout,
                    **options,
                )
        except subprocess.TimeoutExpired:
            raise Error("bdpan 请求超时，结果未知。请检查网络和代理，勿重复转存。") from None
        except (OSError, subprocess.SubprocessError):
            raise Error(
                "bdpan 或代理工具启动失败，结果未知。请检查可执行文件和代理配置。"
            ) from None
        if self.route.mode == "graftcp" and result.returncode and not result.stdout.strip():
            raise Error(
                "graftcp 未返回 bdpan 结果。请检查工具版本及系统限制，勿关闭保护或重复转存。"
            )
        try:
            return decode(result)
        except NetworkFailure as exc:
            if local.WINDOWS:
                environment_hint = "请核对 Windows 系统代理、免代理规则和环境变量。部分 bdpan 请求可能忽略代理环境变量。"
            elif sys.platform == "linux":
                environment_hint = "若代理环境变量未生效，请检查代理端口，或在 Linux 上安装可信的 graftcp 并使用 --proxy-mode graftcp。"
            else:
                environment_hint = "若代理环境变量未生效，请检查代理端口，或安装 proxychains4 并使用 --proxy-mode proxychains。"
            hint = {
                "env": environment_hint,
                "direct": "当前为直连，请检查网络、代理设置与 NO_PROXY。",
                "proxychains": "请核对代理协议、监听端口和 proxychains4 与当前 bdpan 的兼容性。",
                "graftcp": "请检查本地 DNS、代理端口、graftcp 版本与系统限制。勿关闭系统保护。",
            }[self.route.mode]
            raise NetworkFailure(
                str(exc) + hint + "可用 share status --check-network 复查。"
            ) from None

    def version(self):
        if self._version:
            return self._version
        data = unwrap(self._run("version"))
        version = str(data.get("version", "")) if isinstance(data, dict) else ""
        match = re.fullmatch(r"v?([0-9]{1,4})\.([0-9]{1,4})\.([0-9]{1,4})", version)
        if not match or tuple(map(int, match.groups())) < (3, 9, 0):
            raise Error("分享功能请使用百度官方 bdpan 3.9.0 或更新版本。")
        self._version = version
        return version

    def status(self, check_network=False):
        version = self.version()
        profile = self.profile(required=False)
        report = {
            "status": "ready" if profile else "login_required",
            "bdpan_version": version,
            "authenticated": bool(profile),
            "proxy": self.route.public(),
            "network_checked": False,
            "message": "请确认 bdpan 使用的是预期账号。下载分享会在该账号中保留副本。"
            if profile
            else "请先在本机单独登录百度官方 bdpan，再使用分享功能。",
        }
        if check_network and profile:
            try:
                # Call a read-only API and never copy any quota data into the report.
                quota = unwrap(self._run("quota", timeout=30))
                if not isinstance(quota, dict) or not any(
                    str(quota.get(key, "")).isdigit()
                    for key in ("total_bytes", "used_bytes", "total", "used")
                ):
                    raise Error("bdpan 未返回可用的容量查询结果，联网检查未通过。")
                report["network_checked"] = True
            except Error as exc:
                report.update(status="failed", error=str(exc), message="只读联网检查未通过。")
        return report

    def profile(self, *, required=True):
        self.version()
        data = unwrap(self._run("whoami"))
        if not isinstance(data, dict) or any(
            type(data.get(k)) is not bool for k in ("authenticated", "has_valid_token")
        ):
            raise Error("bdpan 登录状态不完整，请检查官方 CLI 版本和登录状态。")
        if not data["authenticated"] or not data["has_valid_token"]:
            if not required:
                return None
            raise Error("请先在本机单独登录百度官方 bdpan 并确认账号。Panread 登录不能替代它。")
        # Some releases expose no account identifier. Bind to the reported login
        # context and config location in that case, without reading bdpan's secrets.
        identity = next(
            (data[k] for k in ("uid", "uk", "user_id", "username") if data.get(k)), None
        )
        if not identity:
            identity = data.get("expires_at")
        if not identity:
            raise Error("无法确定 bdpan 登录状态。")
        config = os.environ.get("BDPAN_CONFIG_DIR")
        if local.WINDOWS:
            config = str(local.canonical(Path(config or Path.home() / ".config" / "bdpan")))
        return fingerprint([self.executable, config, identity])

    def listing(self, link, parent=""):
        """A missing link means a staged folder. Never allow arbitrary cloud paths here."""
        if link is None and not re.fullmatch(r"/apps/bdpan/Panread-[a-f0-9]{24}(/.+)?", parent):
            raise Error("转存目录不正确。")
        if parent:
            relative(parent[1:])
        limit = 100 if link else 1000
        seen = set()
        count = 0
        for page in range(1, MAX_ITEMS // limit + 2):
            if link:
                args = ["transfer", "list", link, "--page", str(page), "--page-size", str(limit)]
                if parent:
                    args.extend(["--source-dir", parent])
            else:
                args = ["ls", parent, "--limit", str(limit), "--start", str(count)]
            raw, more = rows(self._run(*args), limit)
            for record in raw:
                entry = item(record, parent, staged=link is None)
                key = normalized(entry.name)
                if key in seen:
                    raise Error("目录中有重名、近似名称或分页重复。为避免覆盖，已停止。")
                seen.add(key)
                count += 1
                if count > MAX_ITEMS:
                    raise Error("目录过大，请选择更小的目录。")
                yield entry
            if not raw or not more:
                return
        raise Error("目录分页过多，请缩小选择范围。")

    def transfer(self, link, ids, stage):
        if not re.fullmatch(r"/apps/bdpan/Panread-[a-f0-9]{24}", stage):
            raise Error("转存目录不正确。")
        selection = ",".join(ids)
        if (
            not ids
            or len(set(ids)) != len(ids)
            or any(not re.fullmatch(r"[0-9]{1,24}", fid) for fid in ids)
        ):
            raise Rejected("分享所选文件标识有误或重复，请重新查询。")
        if len(selection) > 100000:
            raise Rejected("同时选择的项目太多，请选择更小的目录。")
        raw = self._run(
            "transfer", "select", link, "--fsid", selection, "--dir", stage, timeout=300
        )
        if not isinstance(raw, dict):
            raise Error(BAD_FORMAT)
        data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
        task = str(
            data.get("task_id")
            or data.get("taskid")
            or raw.get("task_id")
            or raw.get("taskid")
            or ""
        )
        submitted = any(part.get("status") == "submitted" for part in (raw, data))
        return submitted, task if re.fullmatch(r"[0-9]{1,32}", task) else ""

    def download(self, remote, destination):
        if not re.fullmatch(r"/apps/bdpan/Panread-[a-f0-9]{24}/.+", remote):
            raise Error("转存文件路径无效。")
        relative(remote[1:])
        self._run("download", remote, str(destination), timeout=3600)
