"""Renewal tests with mocked HTTP and Firefox. No real network."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from evx import cookies as ck
from evx import login as lg


class FakeResp:
    def __init__(self, status_code, payload, headers=None):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)
        self.headers = headers or {}

    def json(self):
        return self._payload


FUTURE = 9999999999  # far-future expiry, epoch seconds


def _jar():
    return [{"name": "hatch_sess", "domain": "muse.ai", "path": "/",
             "secure": True, "expires": FUTURE, "value": "SESS1"},
            {"name": "datr", "domain": ".muse.ai", "path": "/",
             "secure": True, "expires": FUTURE, "value": "DATR1"}]


class RefreshTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cookie_file = os.path.join(tmp.name, "cookies.txt")
        self.meta_file = os.path.join(tmp.name, "session.json")

    def _mock_http(self, set_cookie=None):
        post = mock.patch.object(lg.rq, "post").start()
        get = mock.patch.object(lg.rq, "get").start()
        self.addCleanup(mock.patch.stopall)
        headers = {"set-cookie": set_cookie} if set_cookie else {}
        post.return_value = FakeResp(200, {"access_token": "AT"}, headers)
        get.return_value = FakeResp(200, {"vm_id": "vm-123"})
        return post, get

    def test_refresh_saves_and_reports(self):
        self._mock_http()
        with mock.patch.object(ck, "read_firefox_cookies",
                               return_value=(_jar(), "firefox (test)")):
            rep = lg.refresh_session(source="firefox", cookie_file=self.cookie_file,
                                     meta_file=self.meta_file)
        self.assertTrue(rep["ok"])
        self.assertTrue(rep["updated"])
        self.assertEqual(rep["vm_id"], "vm-123")
        self.assertGreater(rep["days_left"], 100)
        self.assertFalse(rep["warning"])
        with open(self.cookie_file) as fh:
            self.assertIn("hatch_sess=SESS1", fh.read())
        meta = ck.load_session_meta(self.meta_file)
        self.assertEqual(meta["hatch_sess_expires"], FUTURE)
        # Second time: nothing to update.
        with mock.patch.object(ck, "read_firefox_cookies",
                               return_value=(_jar(), "firefox (test)")):
            rep2 = lg.refresh_session(source="firefox", cookie_file=self.cookie_file,
                                      meta_file=self.meta_file)
        self.assertFalse(rep2["updated"])

    def test_refresh_captures_rotated_cookie(self):
        rotated = "hatch_sess=SESS2; Expires=Wed, 01 Jan 2031 00:00:00 GMT; Path=/"
        self._mock_http(set_cookie=rotated)
        with mock.patch.object(ck, "read_firefox_cookies",
                               return_value=(_jar(), "firefox (test)")):
            rep = lg.refresh_session(source="firefox", cookie_file=self.cookie_file,
                                     meta_file=self.meta_file)
        with open(self.cookie_file) as fh:
            saved = fh.read()
        self.assertIn("hatch_sess=SESS2", saved)
        self.assertNotIn("SESS1", saved)
        self.assertTrue(rep["updated"])

    def test_refresh_never_overwrites_with_empty(self):
        with open(self.cookie_file, "w") as fh:
            fh.write("hatch_sess=BUENA; datr=DATR1\n")
        with mock.patch.object(ck, "read_firefox_cookies",
                               return_value=([], "firefox (vacio)")):
            with self.assertRaises(lg.AuthError):
                lg.refresh_session(source="firefox", cookie_file=self.cookie_file,
                                   meta_file=self.meta_file)
        with open(self.cookie_file) as fh:
            self.assertIn("hatch_sess=BUENA", fh.read())

    def test_set_cookie_expiry_parse(self):
        exp = ck.set_cookie_expiry("hatch_sess=X; Expires=Wed, 01 Jan 2031 00:00:00 GMT")
        self.assertEqual(exp, 1924992000)
        self.assertIsNone(ck.set_cookie_expiry("hatch_sess=X; Path=/"))

    def test_daemon_stops_after_n(self):
        calls = []

        def fake_refresh():
            calls.append(1)
            return {"ok": True, "source": "test", "updated": False,
                    "days_left": 30, "warning": False}

        logs = []
        rounds = lg.run_daemon(interval_seconds=60, stop_after=3,
                               sleep=lambda s: None,
                               refresh_fn=fake_refresh, log=logs.append)
        self.assertEqual(rounds, 3)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(logs), 3)

    def test_daemon_survives_failures(self):
        state = {"n": 0}

        def flaky():
            state["n"] += 1
            if state["n"] == 1:
                raise RuntimeError("network down")
            return {"ok": True, "source": "test", "updated": False,
                    "days_left": 5, "warning": False}

        logs = []
        lg.run_daemon(interval_seconds=60, stop_after=2,
                      sleep=lambda s: None, refresh_fn=flaky, log=logs.append)
        self.assertEqual(state["n"], 2)
        self.assertIn("failed", logs[0])


if __name__ == "__main__":
    unittest.main()
