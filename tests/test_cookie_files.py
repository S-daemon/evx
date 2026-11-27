"""`evx export-cookies --browser all` and login/refresh from the files."""
import json
import os
import tempfile
import unittest
from unittest import mock

from evx import cookies as ck
from evx import login as lg
from evx.__main__ import main
from evx.cookies import (CookieError, cookie_file_expiry, find_cookie_files,
                         write_netscape_cookies)
from evx.login import AuthError


class FakeResp:
    def __init__(self, status_code, payload, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)
        self.headers = headers or {}

    def json(self):
        return self._payload


def _jar(name, value, expires):
    return [{"name": name, "value": value, "domain": ".muse.ai",
             "path": "/", "secure": True, "expires": expires}]


def _write(path, jar):
    write_netscape_cookies(jar, path)


class CookieFileDiscoveryTests(unittest.TestCase):
    def test_expiry_from_netscape_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cookies.txt")
            _write(path, _jar("hatch_sess", "SESS1", 4102444800))
            self.assertEqual(cookie_file_expiry(path), 4102444800)

    def test_no_expiry_for_header_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cookies.txt")
            with open(path, "w") as fh:
                fh.write("hatch_sess=SESS1; datr=DATR1\n")
            self.assertIsNone(cookie_file_expiry(path))

    def test_find_files_newest_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = os.path.join(tmp, "cookies-firefox.txt")
            new = os.path.join(tmp, "cookies-edge.txt")
            bad = os.path.join(tmp, "cookies-chrome.txt")
            _write(old, _jar("hatch_sess", "OLD", 1000000000))
            _write(new, _jar("hatch_sess", "NEW", 2000000000))
            _write(bad, _jar("datr", "DATR1", 2000000000))  # no hatch_sess
            with mock.patch.object(ck, "EVX_CONFIG_DIR", tmp), \
                 mock.patch.object(ck, "LEGACY_COOKIE_FILE",
                                   os.path.join(tmp, "nope.txt")):
                found = find_cookie_files()
            self.assertEqual([p for p, _ in found], [new, old])


class LoginFromFilesTests(unittest.TestCase):
    def test_tries_next_file_when_first_is_expired(self):
        session = mock.Mock()
        session.vm_id = "vm-123"
        files = [("/tmp/cookies-edge.txt", 2000000000),
                 ("/tmp/cookies-firefox.txt", 1000000000)]
        with mock.patch.object(lg, "login",
                               side_effect=[AuthError("expired"), session]), \
             mock.patch("evx.cookies.find_cookie_files",
                        return_value=files), \
             mock.patch("evx.cookies.load_cookies",
                        side_effect=["hatch_sess=OLD", "hatch_sess=NEW"]):
            sess, header, origin = lg.login_from_cookie_files()
        self.assertIs(sess, session)
        self.assertEqual(header, "hatch_sess=NEW")
        self.assertEqual(origin, "file /tmp/cookies-firefox.txt")

    def test_no_files_is_an_error(self):
        with mock.patch("evx.cookies.find_cookie_files", return_value=[]):
            with self.assertRaises(AuthError):
                lg.login_from_cookie_files()

    def test_login_browser_cookies_command(self):
        session = mock.Mock()
        session.vm_id = "vm-123"
        with tempfile.TemporaryDirectory() as tmp:
            cookie_file = os.path.join(tmp, "cookies.txt")
            with mock.patch("evx.login.login_from_cookie_files",
                            return_value=(session, "hatch_sess=NEW",
                                          "file /tmp/cookies-edge.txt")), \
                 mock.patch("evx.__main__.DEFAULT_COOKIE_FILE", cookie_file):
                rc = main(["login", "--browser", "cookies"])
            self.assertEqual(rc, 0)
            with open(cookie_file) as fh:
                self.assertIn("hatch_sess=NEW", fh.read())


class ExportAllTests(unittest.TestCase):
    def test_continues_after_a_failure(self):
        def fake_jar(browser, cdp_host=None):
            if browser == "chrome":
                raise CookieError("on Windows, read Chromium cookies over CDP")
            return _jar("hatch_sess", "SESS1", 4102444800), f"{browser} (test)"
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("evx.__main__._jar_from_browser",
                            side_effect=fake_jar):
                rc = main(["export-cookies", "--browser", "all",
                           "--output-dir", tmp])
            self.assertEqual(rc, 0)
            self.assertTrue(os.path.exists(os.path.join(tmp, "cookies-firefox.txt")))
            self.assertFalse(os.path.exists(os.path.join(tmp, "cookies-chrome.txt")))

    def test_all_fail_is_an_error(self):
        with mock.patch("evx.__main__._jar_from_browser",
                        side_effect=CookieError("no browser")):
            with tempfile.TemporaryDirectory() as tmp:
                rc = main(["export-cookies", "--browser", "all",
                           "--output-dir", tmp])
            self.assertEqual(rc, 2)


class RefreshFromFilesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cookie_file = os.path.join(tmp.name, "cookies.txt")
        self.meta_file = os.path.join(tmp.name, "session.json")

    def test_refresh_falls_back_to_second_file(self):
        post = mock.patch.object(lg.rq, "post").start()
        get = mock.patch.object(lg.rq, "get").start()
        self.addCleanup(mock.patch.stopall)
        post.side_effect = [FakeResp(401, {}),
                            FakeResp(200, {"access_token": "AT"})]
        get.return_value = FakeResp(200, {"vm_id": "vm-123"})
        files = [("/tmp/cookies-edge.txt", 2000000000),
                 ("/tmp/cookies-firefox.txt", 1000000000)]
        with mock.patch("evx.cookies.find_cookie_files",
                        return_value=files), \
             mock.patch("evx.cookies.load_cookies",
                        side_effect=["hatch_sess=OLD", "hatch_sess=NEW"]):
            rep = lg.refresh_session(source="cookies",
                                     cookie_file=self.cookie_file,
                                     meta_file=self.meta_file)
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["source"], "file /tmp/cookies-firefox.txt")
        self.assertEqual(rep["vm_id"], "vm-123")
