"""Only use synthetic callbacks and isolated home directories."""

import http.client
import io
import re
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from fs_fixtures import assert_private, file_link, make_public

from panread import approval, auth
from panread.core import Error, Session

ROOT = "/测试资料"
FAKE = "local-test-" + "z" * 24
BASE = "https://openapi.baidu.com/oauth/2.0/login_success"
CALLBACK = BASE + "#" + urlencode({"access_token": FAKE, "expires_in": 900})


class TemporaryHome(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        patcher = patch.object(Path, "home", return_value=Path(home.name))
        patcher.start()
        self.addCleanup(patcher.stop)


class SessionTests(TemporaryHome):
    def test_parse_and_bound_lifetime(self):
        now = 100000
        with patch("panread.auth.time.time", return_value=now):
            result = auth.parse_result(CALLBACK, ROOT, 8)
            self.assertEqual(result.expires, now + 900)
            self.assertEqual(result.token, FAKE)
            self.assertNotIn(FAKE, repr(result))
            longer = auth.parse_result(CALLBACK.replace("900", "86400"), ROOT, 1)
            self.assertEqual(longer.expires, now + 3600)

    def test_refuse_unexpected_callback(self):
        for bad in [
            FAKE,
            CALLBACK.replace("https:", "http:"),
            CALLBACK.replace(".com", ".com.invalid"),
            CALLBACK.replace("900", "1"),
            CALLBACK + "&access_token=another",
            CALLBACK.replace("/oauth/", "/x/"),
        ]:
            with self.assertRaises(Error) as exc:
                auth.parse_result(bad, ROOT, 8)
            self.assertNotIn(FAKE, str(exc.exception))

    def test_session_is_private_and_never_replaced(self):
        value = auth.parse_result(CALLBACK, ROOT, 2)
        auth.save_new(value)
        f = auth.session_file()
        assert_private(self, f)
        assert_private(self, f.parent)
        with self.assertRaises(Error):
            auth.save_new(Session(ROOT, "unused"))
        self.assertEqual(auth.load_session(), value)
        auth.logout()
        self.assertFalse(f.exists())
        auth.logout()

    def test_expired_and_overpermissive_session(self):
        auth.save_new(Session(ROOT, FAKE, 1))
        with self.assertRaisesRegex(Error, "过期"):
            auth.load_session()
        make_public(auth.session_file())
        with self.assertRaisesRegex(Error, "600|ACL"):
            auth.load_session()

    def test_ignore_symlink_and_untrusted_directory(self):
        f = auth.session_file()
        other = f.parent / "other"
        other.write_bytes(b"test")
        file_link(f, other)
        with self.assertRaises(Error):
            auth.load_session()
        with self.assertRaises(Error):
            auth.logout()
        f.unlink()
        self.assertEqual(other.read_bytes(), b"test")
        make_public(f.parent)
        with self.assertRaisesRegex(Error, "700|ACL"):
            auth.session_file()

    def test_unchanged_login_is_not_implicit_reauth(self):
        auth.save_new(Session(ROOT, FAKE, int(time.time()) + 1800))
        with self.assertRaisesRegex(Error, "已有"):
            auth.login(ROOT)


class LoopbackTests(TemporaryHome):
    def start_server(self, server):
        self.server = server
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.assertEqual(self.server.server_address[0], "127.0.0.1")

    def request(self, method="GET", path="/", fields=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            params = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": self.server.origin,
            }
            params.update(headers or {})
            conn.request(
                method, path, None if fields is None else urlencode(fields), headers=params
            )
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode()
        finally:
            conn.close()


class BrowserTests(LoopbackTests):
    def setUp(self):
        super().setUp()
        self.start_server(auth.make_server(ROOT, 8))

    def fields(self):
        status, headers, body = self.request()
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIn('type="password"', body)
        state = re.search(r'name="state" value="([^"]+)"', body).group(1)
        return {"state": state, "result": CALLBACK}

    def test_happy_path_no_reflection_or_logging(self):
        out = io.StringIO()
        with (
            redirect_stdout(out),
            redirect_stderr(out),
            patch("panread.auth.Client.probe") as probe,
        ):
            status, _, body = self.request("POST", "/finish", self.fields())
        self.assertEqual(status, 200)
        self.assertTrue(self.server.finished)
        self.assertNotIn(FAKE, body + out.getvalue())
        self.assertNotIn("<form", body)
        self.assertEqual(auth.load_session().root, ROOT)
        self.assertFalse(auth.load_session().allow_write)
        probe.assert_called_once_with()

    def test_wrong_host_origin_or_state(self):
        form = self.fields()
        self.assertEqual(self.request(headers={"Host": "example.org"})[0], 404)
        for headers in (
            {"Host": "example.org"},
            {"Origin": "null"},
            {"Origin": "https://example.org"},
        ):
            self.assertEqual(self.request("POST", "/finish", form, headers)[0], 403)
        form["state"] = "wrong"
        self.assertEqual(self.request("POST", "/finish", form)[0], 403)
        self.assertFalse(auth.session_file().exists())

    def test_failed_probe_does_not_leave_credential(self):
        with patch("panread.auth.Client.probe", side_effect=OSError(FAKE)):
            status, _, body = self.request("POST", "/finish", self.fields())
        self.assertEqual(status, 400)
        self.assertNotIn(FAKE, body)
        self.assertFalse(self.server.finished)
        self.assertFalse(auth.session_file().exists())

    def test_html_escapes_root_and_notice(self):
        body = auth.page("/<demo>", 8, "state", "<strong>example").decode()
        self.assertNotIn("<demo>", body)
        self.assertNotIn("<strong>example", body)

    def test_extra_checkbox_cannot_enable_management_on_readonly_server(self):
        form = {**self.fields(), "allow_write": "yes"}
        with patch("panread.auth.Client.probe"):
            self.assertEqual(self.request("POST", "/finish", form)[0], 200)
        self.assertFalse(auth.load_session().allow_write)


class ManagementBrowserTests(LoopbackTests):
    def test_checkbox_required_to_enable_write_and_existing_login_unchanged(self):
        self.start_server(auth.make_server(ROOT, 8, allow_write=True))
        _, _, body = self.request()
        self.assertIn('name="allow_write"', body)
        state = re.search(r'name="state" value="([^"]+)"', body).group(1)
        form = {"state": state, "result": CALLBACK}
        with patch("panread.auth.Client.probe") as probe:
            self.assertEqual(self.request("POST", "/finish", form)[0], 400)
            self.assertFalse(auth.session_file().exists())
            probe.assert_not_called()
            form["allow_write"] = "yes"
            self.assertEqual(self.request("POST", "/finish", form)[0], 200)
            probe.assert_called_once()
        self.assertTrue(auth.load_session().allow_write)


class DeleteBrowserTests(LoopbackTests):
    def setUp(self):
        super().setUp()
        self.start_server(approval.confirmation_server("<example>", "范例.txt"))
        status, headers, body = self.request()
        self.assertEqual(status, 200)
        self.assertNotIn("<example>", body)
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        nonce = re.search(r'name="nonce" value="([^"]+)"', body).group(1)
        self.form = {"action": "delete", "nonce": nonce, "name": "范例.txt"}

    def test_requires_valid_host_origin_nonce_and_action(self):
        for headers in (
            {"Host": "localhost"},
            {"Origin": "null"},
            {"Origin": "https://example.org"},
        ):
            self.assertEqual(self.request("POST", "/confirm", self.form, headers)[0], 403)
        invalid = {**self.form, "nonce": "wrong"}
        self.assertEqual(self.request("POST", "/confirm", invalid)[0], 403)
        self.assertIsNone(self.server.decision)
        self.assertEqual(self.request("POST", "/confirm", self.form)[0], 200)
        self.assertIs(self.server.decision, True)
        self.assertEqual(self.request("POST", "/confirm", self.form)[0], 403)

    def test_incorrect_name_is_cancellation(self):
        self.form["name"] = "other.txt"
        self.assertEqual(self.request("POST", "/confirm", self.form)[0], 200)
        self.assertIs(self.server.decision, False)

    def test_cancel_button_wins_even_with_correct_name(self):
        self.form["action"] = "cancel"
        self.assertEqual(self.request("POST", "/confirm", self.form)[0], 200)
        self.assertIs(self.server.decision, False)
