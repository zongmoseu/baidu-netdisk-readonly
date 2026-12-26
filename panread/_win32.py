"""Small Win32 boundary. Only imported on Windows. No subprocesses or third-party DLLs."""

import ctypes as c
import msvcrt
import os
from contextlib import contextmanager
from ctypes import wintypes as w
from functools import lru_cache

from .core import Error

_kernel = c.WinDLL("kernel32", use_last_error=True)
_security = c.WinDLL("advapi32", use_last_error=True)
_crypto = c.WinDLL("crypt32", use_last_error=True)
_V = c.c_void_p
_D = w.DWORD
_P = c.POINTER


def _api(library, name, result, *args):
    func = getattr(library, name)
    func.argtypes = args
    func.restype = result
    return func


class _Attributes(c.Structure):
    _fields_ = [("length", _D), ("descriptor", _V), ("inherit", w.BOOL)]


class _Info(c.Structure):
    _fields_ = [
        ("attributes", _D),
        ("created", w.FILETIME),
        ("accessed", w.FILETIME),
        ("modified", w.FILETIME),
        ("volume", _D),
        ("high", _D),
        ("low", _D),
        ("links", _D),
        ("index_high", _D),
        ("index_low", _D),
    ]


class _Blob(c.Structure):
    _fields_ = [("size", _D), ("data", _V)]


_close = _api(_kernel, "CloseHandle", w.BOOL, w.HANDLE)
_free = _api(_kernel, "LocalFree", _V, _V)
_process = _api(_kernel, "GetCurrentProcess", w.HANDLE)
_token = _api(_security, "OpenProcessToken", w.BOOL, w.HANDLE, _D, _P(w.HANDLE))
_token_info = _api(_security, "GetTokenInformation", w.BOOL, w.HANDLE, _D, _V, _D, _P(_D))
_sid_string = _api(_security, "ConvertSidToStringSidW", w.BOOL, _V, _P(_V))
_descriptor = _api(
    _security,
    "ConvertStringSecurityDescriptorToSecurityDescriptorW",
    w.BOOL,
    w.LPCWSTR,
    _D,
    _P(_V),
    _V,
)
_get_security = _api(
    _security, "GetSecurityInfo", _D, w.HANDLE, _D, _D, _P(_V), _V, _P(_V), _V, _P(_V)
)
_get_ace = _api(_security, "GetAce", w.BOOL, _V, _D, _P(_V))
_drive_type = _api(_kernel, "GetDriveTypeW", w.UINT, w.LPCWSTR)
_mkdir = _api(_kernel, "CreateDirectoryW", w.BOOL, w.LPCWSTR, _P(_Attributes))
_create = _api(
    _kernel, "CreateFileW", w.HANDLE, w.LPCWSTR, _D, _D, _P(_Attributes), _D, _D, w.HANDLE
)
_info = _api(_kernel, "GetFileInformationByHandle", w.BOOL, w.HANDLE, _P(_Info))
_set_info = _api(_kernel, "SetFileInformationByHandle", w.BOOL, w.HANDLE, _D, _V, _D)
_protect = _api(_crypto, "CryptProtectData", w.BOOL, _P(_Blob), _V, _V, _V, _V, _D, _P(_Blob))
_unprotect = _api(_crypto, "CryptUnprotectData", w.BOOL, _P(_Blob), _V, _V, _V, _V, _D, _P(_Blob))

_READ = 0x80000000
_DELETE = 0x10000
_READ_CONTROL = 0x20000
_READ_ATTRIBUTES = 0x80
_LIST_DIRECTORY = 1
_ADD_SUBDIRECTORY = 4
_SHARE_READ = 1
_SHARE_WRITE = 2
_OPEN_EXISTING = 3
_BACKUP_SEMANTICS = 0x02000000
_OPEN_REPARSE_POINT = 0x00200000
_DIRECTORY = 0x10
_REPARSE = 0x400
_PRIVATE = "需要仅当前用户可访问的 Windows ACL。请使用本机 NTFS，检查目录和文件权限。"


def _check(ok):
    if not ok:
        raise c.WinError(c.get_last_error())


def _sid(pointer):
    string = _V()
    _check(_sid_string(pointer, c.byref(string)))
    try:
        return c.wstring_at(string)
    finally:
        _free(string)


@lru_cache(maxsize=1)
def _user():
    token = w.HANDLE()
    _check(_token(_process(), 8, c.byref(token)))  # TOKEN_QUERY
    try:
        size = _D()
        _token_info(token, 1, None, 0, c.byref(size))  # TokenUser
        data = c.create_string_buffer(size.value)
        _check(_token_info(token, 1, data, size, c.byref(size)))
        return _sid(_V.from_buffer(data))
    finally:
        _close(token)


def local_drive(anchor):
    # Drive letters can refer to network shares. Do not cache drive mappings.
    return _drive_type(anchor) in (2, 3, 5, 6)  # removable, fixed, CD-ROM, RAM disk


def extended(path):
    """Call only on validated absolute local paths, including on systems with MAX_PATH."""
    return "\\\\?\\" + str(path)


def mkdir(path):
    """Install the protected, inheritable user-only DACL at creation, never after writing."""
    descriptor = _V()
    user = _user()
    _check(_descriptor(f"O:{user}D:P(A;OICI;FA;;;{user})", 1, c.byref(descriptor), None))
    try:
        attributes = _Attributes(c.sizeof(_Attributes), descriptor, False)
        _check(_mkdir(extended(path), c.byref(attributes)))
    finally:
        _free(descriptor)


def _private(handle, directory):
    # Accept only the single user ACE we create (including inherited copies).
    # Reject NULL DACLs, extra principals, object ACEs and non-inheriting folders.
    owner, acl, descriptor = _V(), _V(), _V()
    status = _get_security(
        handle, 1, 5, c.byref(owner), None, c.byref(acl), None, c.byref(descriptor)
    )  # SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
    if status:
        raise Error(_PRIVATE)
    try:
        if not owner or not acl or _sid(owner) != _user():
            raise Error(_PRIVATE)
        count = w.WORD.from_address(acl.value + 4).value  # ACL.AceCount
        ace = _V()
        if count != 1 or not _get_ace(acl, 0, c.byref(ace)):
            raise Error(_PRIVATE)
        # ACCESS_ALLOWED_ACE: header (type, flags, size), mask, then SidStart.
        kind, flags = c.string_at(ace, 2)
        if (
            kind != 0
            or flags & 0x0C  # NO_PROPAGATE_INHERIT_ACE or INHERIT_ONLY_ACE
            or (directory and flags & 3 != 3)
            or _sid(ace.value + 8) != _user()
        ):
            raise Error(_PRIVATE)
    finally:
        _free(descriptor)


def _open(path, access, share, *, directory=False, private=False):
    flags = _OPEN_REPARSE_POINT | (_BACKUP_SEMANTICS if directory else 0)
    if private:
        access |= _READ_CONTROL
    handle = _create(extended(path), access, share, None, _OPEN_EXISTING, flags, None)
    _check(handle != _V(-1).value)
    try:
        info = _Info()
        _check(_info(handle, c.byref(info)))
        if (
            info.attributes & _REPARSE
            or bool(info.attributes & _DIRECTORY) != directory
            or (not directory and info.links != 1)
        ):
            raise Error("本机路径含重解析点、硬链接或类型异常的文件。")
        if private:
            _private(handle, directory)
        return handle, info
    except BaseException:
        _close(handle)
        raise


@contextmanager
def directory_handle(path, *, private=False, create_child=False):
    """Do not share DELETE. A checked component cannot be renamed out from under us."""
    # Attribute-only opens are exempt from Win32 sharing checks. LIST_DIRECTORY
    # makes the no-delete share mode effective for the lifetime of this handle.
    handle, info = _open(
        path,
        _LIST_DIRECTORY | _READ_ATTRIBUTES | (_ADD_SUBDIRECTORY if create_child else 0),
        _SHARE_READ | _SHARE_WRITE,
        directory=True,
        private=private,
    )
    try:
        yield [info.volume, (info.index_high << 32) | info.index_low]
    finally:
        _close(handle)


def read_fd(path, *, private=False, exclusive=False):
    # A consuming reader must be the only opener. No close/reopen window before deletion.
    access = _READ | (_DELETE if exclusive else 0)
    handle, _ = _open(path, access, 0 if exclusive else _SHARE_READ, private=private)
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _close(handle)
        raise


def discard(fd):
    flag = w.BOOL(True)
    _check(
        _set_info(msvcrt.get_osfhandle(fd), 4, c.byref(flag), c.sizeof(flag))
    )  # FileDispositionInfo


def dpapi(data, *, decrypt=False):
    """Protect the whole session with the current user's key, never local-machine scope."""
    source = c.create_string_buffer(data)
    blob = _Blob(len(data), c.cast(source, _V))
    result = _Blob()
    operation = _unprotect if decrypt else _protect
    if not operation(c.byref(blob), None, None, None, None, 1, c.byref(result)):  # UI_FORBIDDEN
        raise Error("Windows DPAPI 无法处理本机授权。请核对系统用户或重新登录。")
    try:
        return c.string_at(result.data, result.size)
    finally:
        c.memset(result.data, 0, result.size)
        _free(result.data)


class _ProxyConfig(c.Structure):
    _fields_ = [("auto_detect", w.BOOL), ("pac", _V), ("proxy", _V), ("bypass", _V)]


def proxy_config():
    """Read the current connection's settings without running PAC scripts or WPAD."""
    winhttp = c.WinDLL("winhttp", use_last_error=True)
    get_config = _api(winhttp, "WinHttpGetIEProxyConfigForCurrentUser", w.BOOL, _P(_ProxyConfig))
    release = _api(_kernel, "GlobalFree", _V, _V)
    info = _ProxyConfig()
    if not get_config(c.byref(info)):
        if c.get_last_error() == 2:  # ERROR_FILE_NOT_FOUND: no settings
            return "", "", False
        raise Error("无法读取 Windows 系统代理。请检查当前网络连接。")
    try:
        server = c.wstring_at(info.proxy) if info.proxy else ""
        bypass = c.wstring_at(info.bypass) if info.bypass else ""
        return server, bypass, bool(info.pac)
    finally:
        for value in (info.proxy, info.bypass, info.pac):
            if value:
                release(value)
