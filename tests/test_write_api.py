"""Inspect the XPan request contract locally with a synthetic HTTP opener."""

import io
import json
import time
import unittest
from dataclasses import replace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from panread.core import Error, Session
from panread.write_api import CHUNK, MANAGEMENT, SLICES, Writer, block_digest


def response(payload):
    return io.BytesIO(json.dumps(payload).encode())


class WriteApiTests(unittest.TestCase):
    def setUp(self):
        self.session = Session("/demo", "fake-test-" + "a" * 18, int(time.time()) + 3600, True)
        with patch("panread.write_api.request.build_opener") as network:
            self.writer = Writer(self.session)
            self.send = network.return_value.open

    def request(self, idx=0):
        request = self.send.call_args_list[idx].args[0]
        self.assertEqual(request.get_method(), "POST")
        url = urlsplit(request.full_url)
        query = parse_qs(url.query)
        self.assertEqual(query["access_token"], [self.session.token])
        endpoint = url._replace(query="").geturl()
        if query["method"] == ["upload"]:
            self.assertEqual(endpoint, SLICES)
            self.assertIn("multipart/form-data", request.get_header("Content-type"))
            return query, request.data
        self.assertEqual(endpoint, MANAGEMENT)
        self.assertEqual(request.get_header("Content-type"), "application/x-www-form-urlencoded")
        return query, parse_qs(request.data.decode())

    def test_read_only_expired_and_unknown_request_denied(self):
        with self.assertRaises(Error):
            Writer(replace(self.session, allow_write=False))
        with self.assertRaises(Error):
            self.writer._post("unknown", {}, {})
        self.writer.session = replace(self.session, expires=0)
        with self.assertRaises(Error):
            self.writer.mkdir("/demo/new")
        self.send.assert_not_called()

    def test_reject_other_directory_root_and_rename_across_directories(self):
        for source in ("/demo", "/demo2/b", "/demo/../user", "/outside", "./local", "/demo//x"):
            with self.subTest(source=source), self.assertRaises(Error):
                self.writer.manage("delete", source)
        for operation, target in (
            ("move", "/other/test"),
            ("rename", "/demo/sub/b"),
            ("invalid", "/demo/test"),
            ("copy", "/demo/../file"),
        ):
            with self.assertRaises(Error):
                self.writer.manage(operation, "/demo/a", target)
        with self.assertRaises(Error):
            self.writer.upload("/elsewhere", io.BytesIO(b""), 0, [])
        self.send.assert_not_called()

    def test_mkdir_no_overwrite(self):
        self.send.return_value = response({"errno": 0, "fs_id": 321})
        self.writer.mkdir("/demo/新目录")
        query, form = self.request()
        self.assertEqual(query["method"], ["create"])
        self.assertEqual(form, {"path": ["/demo/新目录"], "isdir": ["1"], "rtype": ["0"]})

    def test_manager_protocol_and_no_overwrite(self):
        for kind in ("move", "copy", "rename", "delete"):
            self.send.reset_mock()
            self.send.return_value = response({"errno": 0, "info": [{"errno": 0}]})
            target = None if kind == "delete" else "/demo/新 文件.txt"
            self.writer.manage(kind, "/demo/a&b.txt", target)
            query, form = self.request()
            self.assertEqual(query["method"], ["filemanager"])
            self.assertEqual(query["opera"], [kind])
            self.assertEqual(form["async"], ["0"])
            files = json.loads(form["filelist"][0])
            if kind == "delete":
                self.assertEqual(files, ["/demo/a&b.txt"])
            else:
                expected = {"path": "/demo/a&b.txt", "newname": "新 文件.txt"}
                if kind != "rename":
                    expected.update(dest="/demo", ondup="fail")
                self.assertEqual(files, [expected])
                self.assertEqual(form["ondup"], ["fail"])

    def test_failure_never_replays_or_returns_server_text(self):
        for payload in (
            {"errno": -6},
            {"errno": 0, "info": [{"errno": -8}]},
            {"errno": 0, "info": [{}]},
            {"errno": 0, "info": []},
            {},
        ):
            payload["message"] = self.session.token
            self.send.reset_mock()
            self.send.return_value = response(payload)
            with self.assertRaises(Error) as error:
                self.writer.manage("delete", "/demo/a")
            self.assertNotIn(self.session.token, str(error.exception))
            self.send.assert_called_once()
        for failure in (
            TimeoutError(self.session.token),
            HTTPError(MANAGEMENT, 503, self.session.token, {}, response({})),
        ):
            self.send.reset_mock()
            self.send.side_effect = failure
            with self.assertRaises(Error) as error:
                self.writer.mkdir("/demo/a")
            self.assertNotIn(self.session.token, str(error.exception))
            self.send.assert_called_once()

    def test_upload_two_blocks_and_verify_uploaded_content(self):
        data = b"a" * CHUNK + b"last"
        parts = [block_digest(data[:CHUNK]), block_digest(b"last")]
        self.send.side_effect = [
            response({"errno": 0, "uploadid": "sample", "block_list": [1, 0]}),
            response({"md5": parts[1]}),
            response({"errno": 0, "md5": parts[0]}),
            response({"errno": 0, "size": len(data), "path": "/demo/b"}),
        ]
        result = self.writer.upload("/demo/b", io.BytesIO(data), len(data), parts)
        self.assertEqual(result["size"], len(data))
        query, form = self.request()
        self.assertEqual(query["method"], ["precreate"])
        self.assertEqual(form["autoinit"], ["1"])
        self.assertEqual(form["rtype"], ["0"])
        self.assertEqual(json.loads(form["block_list"][0]), parts)
        query, content = self.request(1)
        self.assertEqual(query["partseq"], ["1"])
        self.assertEqual(query["type"], ["tmpfile"])
        self.assertIn(b"\r\n\r\nlast\r\n", content)
        self.assertEqual(self.request(2)[0]["partseq"], ["0"])
        query, form = self.request(3)
        self.assertEqual(query["method"], ["create"])
        self.assertEqual(form["uploadid"], ["sample"])
        self.assertEqual(form["rtype"], ["0"])

    def test_instant_upload_skips_all_additional_posts(self):
        self.send.return_value = response({"errno": 0, "return_type": 2})
        self.writer.upload("/demo/b", io.BytesIO(b"x"), 1, [block_digest(b"x")])
        self.send.assert_called_once()

    def test_reject_invalid_precreate_indices_or_digest_and_skip_merge(self):
        wanted = [block_digest(b"x")]
        for indices in (None, [-1], [0, 0], [1], [True], ["0"]):
            self.send.reset_mock()
            self.send.return_value = response(
                {"errno": 0, "uploadid": "id", "block_list": indices}
            )
            with self.assertRaises(Error):
                self.writer.upload("/demo/b", io.BytesIO(b"x"), 1, wanted)
            self.send.assert_called_once()
        first = {"errno": 0, "uploadid": "id", "block_list": [0]}
        for content, calls in ((b"y", 1), (b"x", 2)):
            self.send.reset_mock()
            self.send.side_effect = [response(first), response({"md5": "wrong"})]
            with self.assertRaises(Error):
                self.writer.upload("/demo/b", io.BytesIO(content), 1, wanted)
            self.assertEqual(self.send.call_count, calls)

    def test_no_redirects_accepted_on_writes(self):
        self.send.side_effect = HTTPError(
            MANAGEMENT, 302, "moved", {"Location": "https://example.org"}, response({})
        )
        with self.assertRaises(Error):
            self.writer.mkdir("/demo/new")
        self.send.assert_called_once()
