"""XPan writes have separate, fixed destinations and are never retried automatically."""

import hashlib
import json
import secrets
import ssl
import time
from contextlib import closing
from http.client import HTTPException
from urllib import error, parse, request

from .core import Error, within
from .transport import NoRedirect, check_error

MANAGEMENT = "https://pan.baidu.com/rest/2.0/xpan/file"
SLICES = "https://d.pcs.baidu.com/rest/2.0/pcs/superfile2"
CHUNK = 4 * 1024 * 1024


def block_digest(data):
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def dumps(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


class Writer:
    """Created only after a plan is accepted. Method-specific request construction."""

    def __init__(self, session):
        if not session.allow_write:
            raise Error("当前是只读登录。管理模式需由本人在登录时单独开启。")
        self.session = session
        self._opener = request.build_opener(
            NoRedirect(), request.HTTPSHandler(context=ssl.create_default_context())
        )

    def _post(self, method, query, body, content_type="application/x-www-form-urlencoded"):
        if method not in {"filemanager", "create", "precreate", "upload"}:
            raise Error("未知的网盘操作。")
        if not self.session.allow_write or self.session.expires <= time.time() + 30:
            raise Error("本机管理授权已过期，操作已中止。")
        endpoint = SLICES if method == "upload" else MANAGEMENT
        args = dict(query, method=method, access_token=self.session.token)
        data = body if isinstance(body, bytes) else parse.urlencode(body).encode("ascii")
        req = request.Request(  # noqa: S310 - fixed HTTPS endpoints, no caller-supplied URL
            endpoint + "?" + parse.urlencode(args),
            data=data,
            method="POST",
            headers={"Content-Type": content_type, "User-Agent": "panread/0.2"},
        )
        try:
            with closing(self._opener.open(req, timeout=90)) as response:
                payload = json.loads(response.read(2 * 1024 * 1024))
            if not isinstance(payload, dict) or not {"errno", "error_code"} & payload.keys():
                # Successful PCS multipart replies sometimes contain only md5 and request_id.
                if not (method == "upload" and isinstance(payload, dict) and payload.get("md5")):
                    raise ValueError
            check_error(payload)
            return payload
        except error.HTTPError as exc:
            with closing(exc):
                try:
                    raw = json.loads(exc.read(32768))
                except (ValueError, OSError):
                    raw = {}
                check_error(raw if isinstance(raw, dict) else {}, exc.code)
            raise Error("写入响应无法确认。") from None
        except (OSError, ValueError, HTTPException, RecursionError):
            raise Error("写入结果未确认，请先检查网盘再决定下一步。未自动重试。") from None

    def mkdir(self, target):
        within(self.session.root, target)
        return self._post("create", {}, {"path": target, "isdir": 1, "rtype": 0})

    def manage(self, operation, source, target=None):
        within(self.session.root, source)
        if operation not in {"move", "copy", "rename", "delete"}:
            raise Error("无效的文件管理操作。")
        form = {"async": 0}
        if operation == "delete":
            item = source
        else:
            within(self.session.root, target)
            dest, _, name = target.rpartition("/")
            item = {"path": source, "newname": name}
            if operation == "rename":
                if dest != source.rpartition("/")[0]:
                    raise Error("重命名不能改变父目录。")
            else:
                item.update(dest=dest, ondup="fail")
            form["ondup"] = "fail"
        form["filelist"] = dumps([item])
        result = self._post("filemanager", {"opera": operation}, form)
        info = result.get("info")
        if info:
            if len(info) != 1 or not isinstance(info[0], dict) or "errno" not in info[0]:
                raise Error("网盘未确认单项操作结果。")
            check_error(info[0])
        elif not result.get("taskid"):
            raise Error("网盘未返回操作明细，请重新查看目录。")
        return result

    def _upload_block(self, path, upload_id, pos, content):
        boundary = "Panread" + secrets.token_hex(18)
        prefix = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file"; filename="file"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        data = prefix + content + f"\r\n--{boundary}--\r\n".encode()
        return self._post(
            "upload",
            {"type": "tmpfile", "path": path, "uploadid": upload_id, "partseq": pos},
            data,
            "multipart/form-data; boundary=" + boundary,
        )

    def upload(self, path, handle, size, digests):
        within(self.session.root, path)
        form = {"path": path, "size": size, "isdir": 0, "rtype": 0, "block_list": dumps(digests)}
        response = self._post("precreate", {}, dict(form, autoinit=1))
        if response.get("return_type") in (2, "2"):
            return response
        upload_id = response.get("uploadid")
        wanted = response.get("block_list")
        if (
            not isinstance(upload_id, str)
            or not upload_id
            or not isinstance(wanted, list)
            or any(type(n) is not int or not 0 <= n < len(digests) for n in wanted)
            or len(set(wanted)) != len(wanted)
        ):
            raise Error("网盘返回的上传分片清单不完整，已停止。")
        for pos in wanted:
            handle.seek(pos * CHUNK)
            data = handle.read(CHUNK)
            if block_digest(data) != digests[pos]:
                raise Error("本地文件发生变化，已停止上传。")
            result = self._upload_block(path, upload_id, pos, data)
            if str(result.get("md5", "")).lower() != digests[pos]:
                raise Error("上传分片未通过校验，未提交合并。")
        return self._post("create", {}, dict(form, uploadid=upload_id))
