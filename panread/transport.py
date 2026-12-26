"""Baidu HTTPS transport. Only the four read operations below can be requested."""

import json
import re
import socket
import ssl
import time
from contextlib import closing
from http.client import HTTPSConnection
from urllib import error, parse, request

from . import local, proxy
from .core import Error

ROUTES = {"list": "file", "search": "file", "listall": "multimedia", "filemetas": "multimedia"}
ORIGINS = ("pan.baidu.com", "d.pcs.baidu.com")
CDN_SUFFIXES = (".baidupcs.com", ".baidu.com", ".baidubce.com", ".baiducontent.com")
JSON_LIMIT = 16 * 1024 * 1024
REDIRECTS = (301, 302, 303, 307, 308)


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _socks_socket(endpoint, address, timeout, source_address):
    """Negotiate an unauthenticated SOCKS5 tunnel, then hand it back to HTTPSConnection."""
    proxy_url = parse.urlsplit(endpoint.url)
    host, port = address
    name = host.encode("ascii")
    if not 1 <= len(name) <= 255 or port != 443:
        raise Error("SOCKS5 目标无效。")
    sock = socket.create_connection((proxy_url.hostname, endpoint.port), timeout, source_address)

    def read(count):
        data = b""
        while len(data) < count:
            block = sock.recv(count - len(data))
            if not block:
                raise OSError("Incomplete SOCKS5 response")
            data += block
        return data

    try:
        sock.sendall(b"\x05\x01\x00")
        if read(2) != b"\x05\x00":
            raise Error("目录登录和个人网盘需要免认证的 SOCKS5 代理。")
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + port.to_bytes(2, "big"))
        if read(3) != b"\x05\x00\x00":
            raise Error("SOCKS5 代理未能连接到百度网盘。")
        kind = read(1)[0]
        length = read(1)[0] if kind == 3 else {1: 4, 4: 16}.get(kind)
        if not length:
            raise Error("SOCKS5 代理响应无效。")
        read(length + 2)
        return sock
    except BaseException:
        sock.close()
        raise


class WindowsHTTPS(request.HTTPSHandler):
    """Apply per-host exceptions to scoped requests, independently of share options."""

    def https_open(self, req):
        settings = proxy.windows_settings()
        host = parse.urlsplit(req.full_url).hostname
        if proxy.windows_excluded(host, settings):
            return super().https_open(req)
        value, _ = proxy.discover(settings)
        if not value:
            return super().https_open(req)
        endpoint = proxy.parse_endpoint(value, inherited=True)
        if endpoint.scheme == "http":
            request.ProxyHandler({}).proxy_open(req, endpoint.url, "https")
            return super().https_open(req)
        if endpoint.scheme != "socks5" or endpoint.authenticated:
            raise Error("Windows 目录登录和个人网盘请使用 HTTP CONNECT 或免认证 SOCKS5 代理。")

        def connection(host, **kwargs):
            conn = HTTPSConnection(host, **kwargs)
            # Override TCP setup only. Keep the original hostname, SNI and certificate checks.
            conn._create_connection = lambda *args: _socks_socket(endpoint, *args)
            return conn

        return self.do_open(connection, req, context=self._context)


def https_opener():
    context = ssl.create_default_context()
    if local.WINDOWS:
        return request.build_opener(
            NoRedirect(), request.ProxyHandler({}), WindowsHTTPS(context=context)
        )
    return request.build_opener(NoRedirect(), request.HTTPSHandler(context=context))


class Retry(Error):
    """Transient error for a metadata request."""


def numeric(value):
    return str(value) if re.fullmatch(r"-?[0-9]{1,10}", str(value)) else "未知"


def check_error(obj, http_status=200):
    if not isinstance(obj, dict):
        raise Error("网盘响应格式不符合预期。")
    code = numeric(obj.get("errno", obj.get("error_code", 0)))
    if code == "31034" or http_status == 429:
        raise Retry("百度限制了请求频率，请稍后重试。")
    if http_status in (500, 502, 503, 504):
        raise Retry("百度服务暂时不可用。")
    if code in ("-6", "110", "111") or http_status == 401:
        raise Error("百度授权无效或已过期，请重新登录。")
    if code != "0" or http_status != 200:
        raise Error(f"百度接口请求失败（HTTP {http_status}，错误码 {code}）。")


def secure_url(raw, *, first=False):
    """Allow bearer credentials only for the initial exact Baidu origins."""
    try:
        parts = parse.urlsplit(raw)
        host = parts.hostname or ""
        valid = (
            parts.scheme in ("http", "https")
            and parts.port in (None, 443)
            and re.fullmatch(r"[a-zA-Z0-9.-]+(?::443)?", parts.netloc)
            and (host in ORIGINS if first else host.endswith(CDN_SUFFIXES))
            and not parts.fragment
            and not any(
                key.lower() in {"access_token", "refresh_token", "authorization"}
                for key, _ in parse.parse_qsl(parts.query, keep_blank_values=True)
            )
        )
        if valid:
            return parts._replace(scheme="https", netloc=host).geturl()
    except (AttributeError, TypeError, ValueError, UnicodeError):
        pass
    raise Error("下载地址或重定向不符合预期。")


class Transport:
    def __init__(self, token):
        self._token = token
        self._opener = https_opener()

    def _open(self, target, media=False):
        # Check the final URL again at the only point where network I/O is performed.
        address = parse.urlsplit(target)
        host = address.hostname or ""
        if (
            address.scheme != "https"
            or address.netloc != host
            or not re.fullmatch(r"[a-z0-9.-]+", host)
            or (not media and host != "pan.baidu.com")
            or (media and host not in ORIGINS and not host.endswith(CDN_SUFFIXES))
            or (host not in ORIGINS and self._token in parse.unquote_plus(target))
        ):
            raise Error("连接目标不在允许范围内。")
        headers = {
            "User-Agent": "pan.baidu.com" if media else "panread/0.2",
            "Accept-Encoding": "identity",
        }
        try:
            req = request.Request(target, headers=headers, method="GET")  # noqa: S310 - HTTPS/host checked above
            return self._opener.open(req, timeout=45 if media else 15)
        except error.HTTPError as exc:
            if media and exc.code in REDIRECTS:
                return exc
            with closing(exc):
                try:
                    obj = json.loads(exc.read(32 * 1024))
                except (OSError, ValueError, RecursionError):
                    obj = {}
                check_error(obj if isinstance(obj, dict) else {}, exc.code)
            raise Error("百度接口请求未完成。") from None
        except (OSError, ValueError):
            raise Retry("无法建立 HTTPS 连接，请检查网络。") from None

    def api(self, method, params, *, retry=True):
        if method not in ROUTES or {"method", "access_token"} & params.keys():
            raise Error("不支持该操作。")
        query = parse.urlencode(dict(params, method=method, access_token=self._token))
        uri = "https://pan.baidu.com/rest/2.0/xpan/" + ROUTES[method] + "?" + query
        for attempt in range(3):
            try:
                with closing(self._open(uri)) as resp:
                    raw = resp.read(JSON_LIMIT + 1)
                if len(raw) > JSON_LIMIT:
                    raise Error("网盘返回的清单过大，请选择更小的目录。")
                try:
                    result = json.loads(raw)
                except (ValueError, RecursionError):
                    raise Error("无法解析百度接口响应。") from None
                check_error(result)
                if not isinstance(result.get("list"), list):
                    raise Error("网盘没有返回文件清单。")
                return result
            except Retry:
                if not retry or attempt == 2:
                    raise
                time.sleep((15, 45)[attempt])

    def stream(self, link):
        """Never pass the OAuth query string onwards to CDN hosts."""
        origin = secure_url(link, first=True)
        suffix = parse.urlencode({"access_token": self._token})
        uri = origin + ("&" if "?" in origin else "?") + suffix
        for _ in range(7):
            response = self._open(uri, media=True)
            if response.status == 200:
                return response
            with closing(response):
                location = response.headers.get("Location")
                if response.status not in REDIRECTS or not location:
                    raise Error("百度未返回完整文件。")
                next_url = parse.urljoin(uri, location)
                if self._token in parse.unquote_plus(next_url):
                    raise Error("已阻止向重定向地址传递授权信息。")
                uri = secure_url(next_url)
        raise Error("下载重定向次数超限。")
