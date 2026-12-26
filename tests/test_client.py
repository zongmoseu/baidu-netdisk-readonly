"""Offline metadata and content tests using only invented directories and byte strings."""

import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from fs_fixtures import assert_private, directory_link

from panread import client, core, transport
from panread.core import Error, Session
from panread.transport import Transport

ROOT = "/演示"
FILE = "课程/阅读.txt"
SAMPLE = "练习文本".encode()
TOKEN = "offline-" + "x" * 24
DIRECT = "https://d.pcs.baidu.com/file/sample"
CDN = "https://files.baidupcs.com/example"


def row(name=FILE, content=SAMPLE, **fields):
    return {
        "path": ROOT + "/" + name,
        "size": len(content),
        "fs_id": 12,
        "isdir": 0,
        "server_mtime": 500,
        **fields,
    }


def response(content, status=200, location=None):
    result = io.BytesIO(content)
    result.status = status
    result.headers = {} if location is None else {"Location": location}
    return result


class DirectoryTests(unittest.TestCase):
    def setUp(self):
        self.http = Mock()
        self.client = client.Client(Session(ROOT, TOKEN), self.http)

    def test_boundary(self):
        self.assertEqual(self.client.session.absolute("."), ROOT)
        self.assertEqual(self.client.session.absolute("a b/书.md"), ROOT + "/a b/书.md")
        for bad in ("", "/", "/.", "/../课程", "relative", "//other"):
            with self.subTest(bad=bad), self.assertRaises(Error):
                core.scope(bad)
        for bad in ("", "..", "a//b", "/资料", "../x", "a/../b", "x\\y", "a\n", "a\u202e"):
            with self.subTest(bad=bad), self.assertRaises(Error):
                self.client.lookup(bad)
        self.http.api.assert_not_called()

    def test_recursive_cursor_and_duplicates(self):
        self.http.api.side_effect = [
            {"list": [row()], "cursor": 7, "has_more": 1},
            {"list": [row(), row("课程/讲义.pdf", fs_id=13)], "has_more": 0},
        ]
        with patch("panread.client.time.sleep"):
            files = list(self.client.entries(mode="tree"))
        self.assertEqual([r.name for r in files], [FILE, "课程/讲义.pdf"])
        self.assertEqual(self.http.api.call_args.args[1]["start"], 7)
        self.assertEqual(set(files[0].public()), {"path", "bytes", "type", "mtime"})

    def test_invalid_cursor_is_not_silently_truncated(self):
        self.http.api.return_value = {"list": [row()], "cursor": 0, "has_more": 1}
        with self.assertRaises(Error):
            list(self.client.entries(mode="tree"))

    def test_keyword_and_paging(self):
        self.http.api.side_effect = [
            {"list": [row()], "has_more": True},
            {"list": [row("课程/阅读2.md")], "has_more": False},
        ]
        result = list(self.client.entries("课程", mode="search", keyword="阅读"))
        self.assertEqual(len(result), 2)
        self.assertEqual(self.http.api.call_args.args[1]["page"], 2)
        self.assertEqual(self.http.api.call_args.args[1]["dir"], ROOT + "/课程")
        for key in ("", "\n", "学" * 11):
            with self.assertRaises(Error):
                list(self.client.entries(mode="search", keyword=key))

    def test_ls_pagination(self):
        rows = [row(f"{i}.txt") for i in range(500)]
        self.http.api.side_effect = [{"list": rows}, {"list": [row("500.txt")]}]
        self.assertEqual(len(list(self.client.entries())), 501)
        self.assertEqual(self.http.api.call_args.args[1]["start"], 500)

    def test_out_of_scope_result_or_invalid_size(self):
        for bad in (
            row(path=ROOT + "副本/阅读.txt"),
            row("课程/../文件"),
            row("课程外/文件"),
            row(size=-1),
            row(isdir=2),
            {},
        ):
            self.http.api.return_value = {"list": [bad]}
            with self.subTest(item=bad), self.assertRaises(Error):
                list(self.client.entries("课程", mode="tree"))

    def test_client_rejects_a_directory_as_file(self):
        self.http.api.return_value = {"list": [row(isdir=1)]}
        with self.assertRaises(Error):
            self.client.lookup(FILE)


class FileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.target = self.folder / "阅读.txt"
        self.http = Mock()
        self.client = client.Client(Session(ROOT, TOKEN), self.http)

    def prepare(self, data=SAMPLE, **meta):
        self.http.api.side_effect = [{"list": [row()]}, {"list": [row(dlink=DIRECT, **meta)]}]
        self.http.stream.return_value = io.BytesIO(data)

    def test_get_checks_bytes_and_hashes(self):
        self.prepare(md5=hashlib.md5(SAMPLE, usedforsecurity=False).hexdigest())
        digest = hashlib.sha256(SAMPLE).hexdigest()
        result = self.client.get(FILE, self.folder, digest.upper())
        self.assertTrue(result["md5_verified"] and result["sha256_verified"])
        self.assertEqual(result["sha256"], digest)
        self.assertEqual(self.target.read_bytes(), SAMPLE)
        assert_private(self, self.target)
        self.assertNotIn(DIRECT, str(result))

    def test_upload_readback_uses_binary_null_sink(self):
        self.prepare()
        entry = self.client.lookup(FILE)
        self.client.verify_content(entry, hashlib.sha256(SAMPLE).hexdigest())
        self.http.stream.assert_called_once_with(DIRECT)

    def test_opaque_server_digest_not_reported_as_verified(self):
        self.prepare(md5="not-a-hex-digest")
        data, result = self.client.read_bytes(FILE)
        self.assertEqual(data, SAMPLE)
        self.assertFalse(result["sha256_verified"] or result["md5_verified"])

    def test_incomplete_oversized_or_inconsistent_body_leaves_nothing(self):
        for data, meta, expected in [
            (SAMPLE[:-1], {}, None),
            (SAMPLE + b"!", {}, None),
            (SAMPLE, {"md5": "0" * 32}, None),
            (SAMPLE, {}, "0" * 64),
        ]:
            self.prepare(data, **meta)
            with self.assertRaises(Error):
                self.client.get(FILE, self.folder, expected)
            self.assertFalse(list(self.folder.iterdir()))

    def test_metadata_change_stops_before_transfer(self):
        for mismatch in ({"fs_id": 99}, {"path": ROOT + "/其它.txt"}, {"server_mtime": 501}):
            self.prepare(**mismatch)
            with self.assertRaises(Error):
                self.client.get(FILE, self.folder)
            self.http.stream.assert_not_called()

    def test_no_overwrite(self):
        self.target.write_bytes(b"already here")
        self.prepare()
        with self.assertRaises(Error):
            self.client.get(FILE, self.folder)
        self.assertEqual(self.target.read_bytes(), b"already here")
        self.http.stream.assert_not_called()

    def test_refuse_symlink(self):
        target = self.folder / "missing"
        if os.name == "nt":
            directory_link(self.target, self.folder)
        else:
            self.target.symlink_to(target)
        self.prepare()
        with self.assertRaises(Error):
            self.client.get(FILE, self.folder)
        self.assertFalse(target.exists())

    def test_name_appears_mid_download(self):
        self.prepare()
        method = "rename" if os.name == "nt" else "link"
        link = getattr(os, method)

        def competing_writer(src, dst):
            Path(dst).write_bytes(b"other file")
            return link(src, dst)

        with patch.object(os, method, competing_writer), self.assertRaises(Error):
            self.client.get(FILE, self.folder)
        self.assertEqual(self.target.read_bytes(), b"other file")

    def test_read_size_limit_applies_before_download(self):
        self.http.api.return_value = {"list": [row(size=client.READ_LIMIT + 1)]}
        with self.assertRaises(Error):
            self.client.read_bytes(FILE)
        self.http.stream.assert_not_called()


class NetworkTests(unittest.TestCase):
    def setUp(self):
        self.http = Transport(TOKEN)
        self.http._opener = Mock()

    def test_only_metadata_get(self):
        for method in ("list", "listall", "search", "filemetas"):
            self.http._opener.open.return_value = response(b'{"errno":0,"list":[]}')
            self.http.api(method, {})
            req = self.http._opener.open.call_args.args[0]
            self.assertEqual(req.get_method(), "GET")
            self.assertEqual(req.host, "pan.baidu.com")
        for bad in ("upload", "filemanager", "share"):
            with self.assertRaises(Error):
                self.http.api(bad, {})
        with self.assertRaises(Error):
            self.http.api("list", {"method": "create"})
        self.assertEqual(self.http._opener.open.call_count, 4)

    def test_rate_limit_then_success(self):
        self.http._opener.open.side_effect = [
            HTTPError(DIRECT, 400, "bad", {}, io.BytesIO(b'{"errno":31034}')),
            response(b'{"errno":0,"list":[]}'),
        ]
        with patch("panread.transport.time.sleep") as pause:
            self.assertEqual(self.http.api("list", {})["list"], [])
        pause.assert_called_once()

    def test_error_does_not_reflect_server_content(self):
        self.http._opener.open.return_value = response(
            json.dumps({"errno": 404, "errmsg": TOKEN, "dlink": DIRECT}).encode()
        )
        with self.assertRaises(Error) as caught:
            self.http.api("list", {})
        self.assertNotIn(TOKEN, str(caught.exception))
        self.assertNotIn(DIRECT, str(caught.exception))

    def test_only_first_download_host_receives_token(self):
        self.http._opener.open.side_effect = [
            HTTPError(DIRECT, 302, "redirect", {"Location": CDN}, io.BytesIO()),
            response(SAMPLE),
        ]
        with self.http.stream(DIRECT) as stream:
            self.assertEqual(stream.read(), SAMPLE)
        initial, second = self.http._opener.open.call_args_list
        self.assertIn(TOKEN, initial.args[0].full_url)
        self.assertEqual(second.args[0].full_url, CDN)
        self.assertNotIn(TOKEN, str(second.args[0].headers))

    def test_reject_unexpected_hosts_and_redirects(self):
        for target in (
            "https://example.org/a",
            "https://baidu.com.example.org/",
            "file:///tmp/x",
            "http://name@pan.baidu.com/a",
            "https://pan.baidu.com:8000/",
        ):
            with self.assertRaises(Error):
                transport.secure_url(target, first=True)
        for target in ("https://example.org/a", CDN + "?access_token=invalid", CDN + "/" + TOKEN):
            self.http._opener.open.return_value = response(b"", 302, target)
            with self.assertRaises(Error):
                self.http.stream(DIRECT)
        self.assertEqual(self.http._opener.open.call_count, 3)
