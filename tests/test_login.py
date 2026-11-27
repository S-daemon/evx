"""Login tests with mocked HTTP. They never touch muse.ai."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from evx import cookies as ck
from evx import login as lg


class FakeResp:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)
        self.headers = {}

    def json(self):
        return self._payload


def _fake_firefox_db(path):
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE moz_cookies "
               "(host, name, path, isSecure, expiry, value, originAttributes)")
    db.execute("INSERT INTO moz_cookies VALUES "
               "('muse.ai', 'hatch_sess', '/', 1, 9999999999000, 'SESS1', '')")
    db.execute("INSERT INTO moz_cookies VALUES "
               "('.muse.ai', 'datr', '/', 1, 9999999999000, 'DATR1', '')")
    db.execute("INSERT INTO moz_cookies VALUES "
               "('muse.ai', 'hatch_sess', '/', 1, 1000, 'VIEJA', '')")
    db.commit()
    db.close()


class CookieFileTests(unittest.TestCase):
    def _write(self, content):
        fd, path = tempfile.mkstemp()
        with os.fdopen(fd, "w") as fh:
            fh.write(content)
        self.addCleanup(os.remove, path)
        return path

    def test_line_format(self):
        p = self._write("hatch_sess=AAA; datr=BBB\n")
        self.assertEqual(ck.load_cookies(p), "hatch_sess=AAA; datr=BBB")

    def test_json_format(self):
        p = self._write(json.dumps({"cookies": {"hatch_sess": "AAA", "datr": "BBB"}}))
        self.assertEqual(ck.load_cookies(p), "hatch_sess=AAA; datr=BBB")

    def test_netscape_jar(self):
        p = self._write(".muse.ai\tTRUE\t/\tTRUE\t9999999999\thatch_sess\tAAA\n"
                        "example.com\tTRUE\t/\tFALSE\t9999999999\tx\ty\n")
        self.assertEqual(ck.load_cookies(p), "hatch_sess=AAA")

    def test_garbage_raises(self):
        p = self._write("nada que ver\n")
        with self.assertRaises(ck.CookieError):
            ck.load_cookies(p)


class FirefoxTests(unittest.TestCase):
    def test_newest_unexpired_wins(self):
        with tempfile.TemporaryDirectory() as home:
            prof = os.path.join(home, ".mozilla", "firefox", "abc.default")
            os.makedirs(prof)
            _fake_firefox_db(os.path.join(prof, "cookies.sqlite"))
            with mock.patch.object(ck, "firefox_roots", return_value=[os.path.join(home, ".mozilla", "firefox")]):
                jar, source = ck.read_firefox_cookies()
        vals = {c["name"]: c["value"] for c in jar}
        self.assertEqual(vals["hatch_sess"], "SESS1")
        self.assertEqual(vals["datr"], "DATR1")
        self.assertIn("firefox", source)

    def test_header(self):
        jar = [{"name": "hatch_sess", "value": "AAA"}, {"name": "datr", "value": "BBB"}]
        self.assertEqual(ck.jar_to_header(jar), "hatch_sess=AAA; datr=BBB")


class LoginFlowTests(unittest.TestCase):
    COOKIES = "hatch_sess=AAA; datr=BBB"

    def _mock_http(self):
        post = mock.patch.object(lg.rq, "post").start()
        get = mock.patch.object(lg.rq, "get").start()
        self.addCleanup(mock.patch.stopall)
        post.side_effect = lambda url, **kw: {
            "https://muse.ai/api/auth/check": FakeResp(200, {"access_token": "AT"}),
            "https://muse.ai/api/hatch/token": FakeResp(200, {"token": "HT"}),
        }[url]
        get.return_value = FakeResp(200, {"vm_id": "vm-123"})
        return post, get

    def test_full_login(self):
        self._mock_http()
        sess = lg.login(self.COOKIES)
        self.assertEqual(sess.vm_id, "vm-123")
        self.assertEqual(sess.access_token, "AT")
        self.assertEqual(sess.hatch_token, "HT")
        self.assertIn("vm_id=vm-123", sess.ws_url)
        self.assertNotIn("AT", repr(sess))
        self.assertNotIn("HT", repr(sess))

    def test_no_hatch_sess(self):
        with self.assertRaises(lg.AuthError):
            lg.login("datr=BBB")

    def test_expired_cookies(self):
        with mock.patch.object(lg.rq, "post",
                               return_value=FakeResp(401, {"error": "no"})):
            with self.assertRaises(lg.AuthError):
                lg.fetch_access_token(self.COOKIES)

    def test_vm_restarting(self):
        with mock.patch.object(lg.rq, "get",
                               return_value=FakeResp(200, {"status": "unavailable"})):
            with self.assertRaises(lg.VMUnavailable):
                lg.fetch_session_info(self.COOKIES)

    def test_status(self):
        self._mock_http()
        self.assertEqual(lg.status(self.COOKIES)["vm_id"], "vm-123")


if __name__ == "__main__":
    unittest.main()
