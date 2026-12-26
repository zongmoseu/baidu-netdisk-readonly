"""Select one proxy policy for all bdpan child processes in a share command."""

import ipaddress
import os
import re
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib import request
from urllib.parse import urlsplit

from . import local
from .core import Error

HELPERS = {
    "proxychains": ("proxychains4", "PANREAD_PROXYCHAINS"),
    "graftcp": ("graftcp", "PANREAD_GRAFTCP"),
}
MODES = ("auto", "env", *HELPERS)
PROXY_KEYS = {"http_proxy", "https_proxy", "all_proxy", "socks_proxy"}
TARGETS = ("pan.baidu.com", "d.pcs.baidu.com")
INVALID = "代理格式无效。请指定 http://主机:端口、socks5://主机:端口、auto 或 direct。"


@dataclass(frozen=True)
class Endpoint:
    scheme: str
    url: str = field(repr=False)
    address: str = field(repr=False)
    port: int = field(repr=False)
    authenticated: bool = False

    @property
    def compatible(self):
        return self.scheme in ("http", "socks5") and bool(self.address) and not self.authenticated


def parse_endpoint(value, *, inherited=False):
    """Only validated numeric addresses and ports can enter a proxychains config."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 2048
        or any(c.isspace() or not c.isprintable() or c in "\\?#" for c in value)
    ):
        raise Error(INVALID)
    if "://" not in value:
        value = "http://" + value
    try:
        parts = urlsplit(value)
        scheme = {"socks5h": "socks5"}.get(parts.scheme, parts.scheme)
        if scheme not in ("http", "https", "socks5") or parts.path not in ("", "/"):
            raise ValueError
        host = parts.hostname
        if (
            not host
            or not host.isascii()
            or parts.netloc.endswith(":")
            or not re.fullmatch(r"[A-Za-z0-9._:-]+", host)
        ):
            raise ValueError
        port = parts.port
        if port is None:
            port = {"http": 80, "https": 443, "socks5": 1080}[scheme]
        if port == 0:
            raise ValueError
        if ":" in host:
            ipaddress.IPv6Address(host)
            if not re.fullmatch(
                r"\[[0-9a-fA-F:.]+\](?::[0-9]+)?", parts.netloc.rsplit("@", 1)[-1]
            ):
                raise ValueError
        authenticated = parts.username is not None or parts.password is not None
        if authenticated and not inherited:
            raise Error(
                "请勿将代理账号或口令写入参数。需要认证时请使用受保护的 HTTPS_PROXY 环境变量。"
            )
        address = ""
        if host == "localhost":
            address = "127.0.0.1"
        elif re.fullmatch(r"[0-9.]+", host):
            address = str(ipaddress.IPv4Address(host))
        return Endpoint(scheme, scheme + "://" + parts.netloc, address, port, authenticated)
    except (ValueError, UnicodeError):
        raise Error(INVALID) from None


def windows_settings():
    if not local.WINDOWS:
        return None
    from ._win32 import proxy_config

    return proxy_config()


def windows_endpoint(settings):
    """Windows protocol keys describe the destination, not the proxy's TLS scheme."""
    server, _, has_pac = settings
    proxies = {}
    for item in server.split(";"):
        item = item.strip()
        if not item:
            continue
        key, sep, value = item.partition("=")
        if not sep:
            key, value = "default", item
        key = key.strip().lower()
        if key in ("https", "http", "socks", "default"):
            if not value.strip() or key in proxies:
                raise Error(INVALID)
            proxies[key] = value.strip()
    for key in ("https", "default", "socks", "http"):
        if key in proxies:
            value = proxies[key]
            if key == "socks" and "://" not in value:
                return "socks5://" + value
            return re.sub(r"^socks://", "socks5://", value, flags=re.I)
    if has_pac:
        raise Error("Windows 使用 PAC 脚本。请配置 HTTPS_PROXY，分享命令也可明确指定 --proxy。")
    return None


def windows_bypass(host, exceptions):
    for pattern in exceptions.lower().split(";"):
        pattern = pattern.strip()
        if not pattern or pattern.startswith("<"):
            continue  # <local> matches unqualified hosts only.
        pattern = re.sub(r"^https://", "", pattern).rstrip("/")
        if pattern.endswith(":443"):
            pattern = pattern[:-4]
        if pattern.startswith("."):
            pattern = "*" + pattern
        regex = re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".")
        if re.fullmatch(regex, host):
            return True
    return False


def windows_excluded(host, settings):
    no_proxy = request.getproxies_environment().get("no", "")
    return (
        windows_bypass(host, settings[1])
        or windows_bypass(host, no_proxy.replace(",", ";"))
        or request.proxy_bypass_environment(host)
        or request.proxy_bypass_environment(host + ":443")
    )


def discover(settings=None):
    """Respect standard environment precedence and the host's proxy exceptions."""
    env = request.getproxies_environment()
    for key in ("https", "all", "socks", "http"):
        if env.get(key):
            value = env[key]
            if key == "socks" and "://" not in value:
                value = "socks5://" + value
            if key == "socks" and value.startswith("socks://"):
                value = "socks5://" + value[len("socks://") :]
            return value, "environment"
    if settings is not None:
        endpoint = windows_endpoint(settings)
        return (endpoint, "system") if endpoint else (None, "none")
    # On macOS urllib consults System Configuration. Some Python releases
    # suppress this fallback when only NO_PROXY is set.
    system = getattr(request, "getproxies_macosx_sysconf", request.getproxies)()
    for key in ("https", "socks", "http"):
        if system.get(key):
            value = system[key]
            if key == "socks" and value.startswith("socks://"):
                value = "socks5://" + value[len("socks://") :]
            return value, "system"
    return None, "none"


def bypass(settings=None):
    # The helper routes an entire child, so it cannot express per-URL exceptions.
    if settings is not None:
        hosts = (
            *TARGETS,
            "pcs.baidu.com",
            "openapi.baidu.com",
            "d.baidupcs.com",
            "d.baidubce.com",
            "d.baiducontent.com",
        )
        if any(windows_excluded(host, settings) for host in hosts):
            return True
    elif any(
        request.proxy_bypass(host) or request.proxy_bypass(host + ":443") for host in TARGETS
    ):
        return True
    for item in request.getproxies_environment().get("no", "").split(","):
        entry = item.strip().lower()
        if entry.endswith(":443"):
            entry = entry[:-4]
        domain = entry.lstrip("*.")
        if entry == "*" or domain in (
            "baidu.com",
            "baidupcs.com",
            "baidubce.com",
            "baiducontent.com",
        ):
            return True
    return False


def helper_path(mode):
    # Never use a relative PATH entry or search the current directory for a helper.
    binary, setting = HELPERS[mode]
    explicit = os.environ.get(setting)
    path = explicit or shutil.which(binary)
    if not path:
        return None
    if os.path.isabs(path):
        try:
            real = Path(path).resolve(strict=True)
            info = real.stat()
            safe = (
                stat.S_ISREG(info.st_mode)
                and os.access(real, os.X_OK)
                and info.st_uid in (0, os.getuid())
                and not info.st_mode & 0o002
                and not real.parent.stat().st_mode & 0o002
                and (explicit or real.parent != Path.cwd().resolve())
            )
            if safe:
                return str(real)
        except (OSError, RuntimeError):
            pass
    if explicit:
        raise Error(f"{setting} 必须指向可信、可执行的 {binary} 绝对路径。")
    return None


@dataclass(frozen=True)
class Route:
    mode: str
    source: str
    endpoint: Endpoint = field(default=None, repr=False)
    helper: str = field(default=None, repr=False)

    def public(self):
        return {
            "mode": self.mode,
            "source": self.source,
            "scheme": self.endpoint.scheme if self.endpoint else None,
        }

    @contextmanager
    def invocation(self, command):
        """Keep proxy settings private to this child. No shell or global config."""
        env = {
            k: v
            for k, v in os.environ.items()
            if k.lower() not in PROXY_KEYS and not k.upper().startswith("PANREAD_")
        }
        p = self.endpoint
        if self.mode in ("direct", "graftcp"):
            # graftcp handles TCP itself. Native proxy settings would send
            # the process to the proxy a second time, especially on a LAN.
            env["NO_PROXY"] = "*"
            if not local.WINDOWS:
                env["no_proxy"] = "*"
        else:
            # Native Go transports that understand the environment still get
            # the selected proxy. Exempt the proxy itself from the helper below.
            url = f"{p.scheme}://{p.address}:{p.port}" if self.helper else p.url
            for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
                env[name] = url
                if not local.WINDOWS:  # Win32 environment keys are case insensitive.
                    env[name.lower()] = url
        if self.mode not in HELPERS:
            if local.WINDOWS and env.get("BDPAN_CONFIG_DIR"):
                env["BDPAN_CONFIG_DIR"] = str(local.local_path(env["BDPAN_CONFIG_DIR"]))
            yield command, {"env": env}
            return
        # A clean working directory prevents loading a library/config from a
        # downloaded project. Both bdpan and its local output use absolute paths.
        for key in ("BDPAN_CONFIG_DIR", "XDG_CONFIG_HOME", "HOME"):
            if env.get(key) and not os.path.isabs(env[key]):
                env[key] = os.path.abspath(env[key])
        with tempfile.TemporaryDirectory(prefix="panread-proxy-") as tmp:
            folder = Path(tmp).resolve()
            conf = folder / "route.conf"
            if self.mode == "graftcp":
                # Pin a single upstream. The helper's own default mode can
                # fall back to a direct connection if an upstream is down.
                kind = "http_proxy" if p.scheme == "http" else "socks5"
                data = f"select_proxy_mode = only_{kind}\n{kind} = {p.address}:{p.port}\n"
                flags = [
                    "--config",
                    str(conf),
                    "--disable-udp",
                    "--disable-dns",
                    "--ignore-local",
                    "--",
                ]
            else:
                data = (
                    "strict_chain\nproxy_dns\ntcp_read_time_out 30000\n"
                    "tcp_connect_time_out 12000\nlocalnet 127.0.0.0/255.0.0.0\n"
                    f"localnet {p.address}/255.255.255.255\n"
                    f"[ProxyList]\n{p.scheme} {p.address} {p.port}\n"
                )
                flags = ["-q", "-f", str(conf)]
            with conf.open("x", encoding="ascii") as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(data)
            yield [self.helper, *flags, *command], {"env": env, "cwd": str(folder)}


def resolve(proxy=None, mode=None):
    """Command flags override Panread settings, then conventional proxy settings."""
    mode = mode or os.environ.get("PANREAD_PROXY_MODE", "auto")
    if mode not in MODES:
        raise Error("PANREAD_PROXY_MODE 需要是 auto、env、proxychains 或 graftcp。")
    source = "option" if proxy is not None else "panread"
    if proxy is None:
        proxy = os.environ.get("PANREAD_PROXY", "auto")
    if proxy == "direct":
        if mode in HELPERS:
            raise Error(f"直连和强制 {mode} 模式不能同时使用。")
        return Route("direct", source)
    settings = windows_settings()
    inherited = proxy == "auto"
    if inherited:
        proxy, source = discover(settings)
        if proxy and bypass(settings):
            proxy, source = None, "bypass"
        if not proxy:
            if mode in HELPERS:
                raise Error("没有可用的代理或目标命中了免代理规则。请检查代理和 NO_PROXY。")
            return Route("direct", source)
    elif bypass(settings):
        raise Error(
            "百度网盘命中了免代理规则。请核对 NO_PROXY 和系统例外，或选择 --proxy direct。"
        )
    endpoint = parse_endpoint(proxy, inherited=inherited)
    # The official Linux builds of bdpan 3.9.0 are static. Do not suggest
    # that a preloader on PATH can handle them. Tracing is always opt-in.
    if local.WINDOWS:
        if mode in HELPERS:
            raise Error(f"Windows 不支持 {mode}。请使用 --proxy-mode env 或 auto。")
        return Route("env", source, endpoint)
    if mode == "auto":
        if os.environ.get("PANREAD_PROXYCHAINS"):
            mode = "proxychains"
        elif sys.platform == "darwin" and endpoint.compatible:
            helper = helper_path("proxychains")
            if helper:
                return Route("proxychains", source, endpoint, helper)
    if mode not in HELPERS:
        return Route("env", source, endpoint)
    if mode == "graftcp" and sys.platform != "linux":
        raise Error("graftcp 仅支持 Linux。请使用 env 或 proxychains。")
    if not endpoint.compatible:
        raise Error(
            f"{mode} 模式支持无需认证的 HTTP 或 SOCKS5 代理，地址须为 IPv4 或 localhost。"
        )
    helper = helper_path(mode)
    if not helper:
        binary, setting = HELPERS[mode]
        raise Error(f"找不到可信的 {binary}。请检查 PATH，或设置 {setting} 绝对路径。")
    return Route(mode, source, endpoint, helper)
