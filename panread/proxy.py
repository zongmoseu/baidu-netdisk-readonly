"""Select one proxy policy for all bdpan child processes in a share command."""

import ipaddress
import os
import re
import shutil
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib import request
from urllib.parse import urlsplit

from .core import Error

MODES = ("auto", "env", "proxychains")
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


def discover():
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


def bypass():
    # The helper routes an entire child, so it cannot express per-URL exceptions.
    if any(request.proxy_bypass(host) or request.proxy_bypass(host + ":443") for host in TARGETS):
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


def helper_path():
    # Never use a relative PATH entry or search the current directory for a helper.
    explicit = os.environ.get("PANREAD_PROXYCHAINS")
    path = explicit or shutil.which("proxychains4")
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
        raise Error("PANREAD_PROXYCHAINS 必须指向可信、可执行的 proxychains4 绝对路径。")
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
        env = {k: v for k, v in os.environ.items() if k.lower() not in PROXY_KEYS}
        if self.mode == "direct":
            env["NO_PROXY"] = env["no_proxy"] = "*"
        else:
            # Native Go transports that understand the environment still get
            # the selected proxy. Exempt the proxy itself from the helper below.
            p = self.endpoint
            url = f"{p.scheme}://{p.address}:{p.port}" if self.helper else p.url
            for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
                env[name] = env[name.lower()] = url
        if self.mode != "proxychains":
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
            data = (
                "strict_chain\nproxy_dns\ntcp_read_time_out 30000\n"
                "tcp_connect_time_out 12000\nlocalnet 127.0.0.0/255.0.0.0\n"
                f"localnet {p.address}/255.255.255.255\n"
                f"[ProxyList]\n{p.scheme} {p.address} {p.port}\n"
            )
            with conf.open("x", encoding="ascii") as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(data)
            yield [self.helper, "-q", "-f", str(conf), *command], {"env": env, "cwd": str(folder)}


def resolve(proxy=None, mode=None):
    """Command flags override Panread settings, then conventional proxy settings."""
    mode = mode or os.environ.get("PANREAD_PROXY_MODE", "auto")
    if mode not in MODES:
        raise Error("PANREAD_PROXY_MODE 需要是 auto、env 或 proxychains。")
    source = "option" if proxy is not None else "panread"
    if proxy is None:
        proxy = os.environ.get("PANREAD_PROXY", "auto")
    if proxy == "direct":
        if mode == "proxychains":
            raise Error("直连和强制 proxychains 模式不能同时使用。")
        return Route("direct", source)
    inherited = proxy == "auto"
    if inherited:
        proxy, source = discover()
        if proxy and bypass():
            proxy, source = None, "bypass"
        if not proxy:
            if mode == "proxychains":
                raise Error("没有可用的代理或目标命中了免代理规则。请检查代理和 NO_PROXY。")
            return Route("direct", source)
    elif bypass():
        raise Error(
            "百度网盘命中了免代理规则。请核对 NO_PROXY 和系统例外，或选择 --proxy direct。"
        )
    endpoint = parse_endpoint(proxy, inherited=inherited)
    forced = mode == "proxychains" or (
        mode == "auto" and bool(os.environ.get("PANREAD_PROXYCHAINS"))
    )
    if mode != "env":
        if endpoint.compatible:
            helper = helper_path()
            if helper:
                return Route("proxychains", source, endpoint, helper)
            if forced:
                raise Error(
                    "找不到可信的 proxychains4。请安装 proxychains-ng 或设置 PANREAD_PROXYCHAINS 绝对路径。"
                )
        elif forced:
            raise Error(
                "proxychains 模式支持无需认证的 HTTP 或 SOCKS5 代理，地址须为 IPv4 或 localhost。"
            )
    return Route("env", source, endpoint)
