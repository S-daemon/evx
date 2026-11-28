"""v0.3.0: the automated login (open a tab, retry) and `evx doctor`."""
import json
import unittest
from unittest import mock

from evx import browsers
from evx.__main__ import main
from evx.cookies import CookieError


def _fake_ws(*replies):
    fake_ws = mock.Mock()
    fake_ws.recv.side_effect = [(json.dumps(r), None) for r in replies]
    return fake_ws


class BrowserWsHelpersTests(unittest.TestCase):
    def test_list_targets_and_create_target(self):
        fake_ws = _fake_ws(
            {"id": 1, "result": {"targetInfos": [
                {"id": "T1", "type": "page", "url": "https://example.com/"}]}},
            {"id": 1, "result": {"targetId": "T9"}},
        )
        with mock.patch("curl_cffi.requests.WebSocket",
                        return_value=fake_ws):
            targets = browsers.list_targets_ws("127.0.0.1", 9222,
                                               "/devtools/browser/abc")
            self.assertEqual(len(targets), 1)
            target_id = browsers.create_target_ws(
                "127.0.0.1", 9222, "/devtools/browser/abc", "https://muse.ai/")
        self.assertEqual(target_id, "T9")
        from curl_cffi.requests import CurlWsFlag
        for call in fake_ws.send.call_args_list:
            self.assertEqual(call.kwargs.get("flags"), CurlWsFlag.TEXT)


class LoginAutoTests(unittest.TestCase):
    def _args(self, extra):
        return ["login"] + extra

    def test_retries_after_opening_a_tab(self):
        session = mock.Mock()
        session.vm_id = "vm-123"
        header_calls = [CookieError("no browser"),
                        ("hatch_sess=SESS1", "cdp (test)")]
        with mock.patch("evx.__main__._header_from_browser",
                        side_effect=header_calls), \
             mock.patch("evx.__main__._file_candidates", return_value=[]), \
             mock.patch("evx.__main__.login", return_value=session) as fake_login, \
             mock.patch("evx.__main__.save_cookies"), \
             mock.patch("evx.__main__._ensure_muse_ai_tab",
                        return_value=True) as fake_ensure, \
             mock.patch("evx.__main__._open_muse_ai_in_default_browser") as fake_open:
            rc = main(self._args([]))
        self.assertEqual(rc, 0)
        fake_ensure.assert_called_once()
        fake_open.assert_not_called()
        fake_login.assert_called_once()

    def test_no_open_skips_the_autofix(self):
        with mock.patch("evx.__main__._header_from_browser",
                        side_effect=CookieError("no browser")), \
             mock.patch("evx.__main__._file_candidates", return_value=[]), \
             mock.patch("evx.__main__._ensure_muse_ai_tab") as fake_ensure, \
             mock.patch("evx.__main__._open_muse_ai_in_default_browser") as fake_open:
            rc = main(self._args(["--no-open"]))
        self.assertEqual(rc, 2)
        fake_ensure.assert_not_called()
        fake_open.assert_not_called()

    def test_falls_back_to_default_browser(self):
        session = mock.Mock()
        session.vm_id = "vm-123"
        header_calls = [CookieError("no browser"),
                        ("hatch_sess=SESS1", "cdp (test)")]
        with mock.patch("evx.__main__._header_from_browser",
                        side_effect=header_calls), \
             mock.patch("evx.__main__._file_candidates", return_value=[]), \
             mock.patch("evx.__main__.login", return_value=session), \
             mock.patch("evx.__main__.save_cookies"), \
             mock.patch("evx.__main__._ensure_muse_ai_tab",
                        return_value=False), \
             mock.patch("evx.__main__._open_muse_ai_in_default_browser",
                        return_value=True) as fake_open:
            rc = main(self._args([]))
        self.assertEqual(rc, 0)
        fake_open.assert_called_once()


class DoctorTests(unittest.TestCase):
    def _run_doctor(self, **patches):
        with mock.patch("evx.__main__.read_firefox_cookies",
                        side_effect=patches.get("firefox", CookieError("no Firefox"))), \
             mock.patch("evx.browsers.read_chromium_cookies",
                        side_effect=patches.get("chromium", CookieError("no Chromium"))), \
             mock.patch("evx.browsers.find_cdp_endpoint",
                        side_effect=patches.get("cdp", CookieError("no CDP"))), \
             mock.patch("evx.browsers.devtools_browser_targets",
                        return_value=patches.get("targets", [])), \
             mock.patch("evx.browsers._cdp_hosts",
                        return_value=["127.0.0.1"]), \
             mock.patch("evx.browsers.list_targets_ws",
                        return_value=patches.get("ws_targets", [])), \
             mock.patch("evx.cookies.find_cookie_files",
                        return_value=patches.get("files", [])), \
             mock.patch("evx.__main__.load_cookies",
                        side_effect=patches.get("saved", CookieError("no saved"))), \
             mock.patch("evx.__main__.status",
                        return_value=patches.get("status", {"ok": True, "vm_id": "vm-1"})):
            import io
            import contextlib
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = main(["doctor"])
            return rc, json.loads(buf.getvalue())

    def test_nothing_present(self):
        rc, rep = self._run_doctor()
        self.assertEqual(rc, 1)
        self.assertFalse(rep["ok"])
        self.assertEqual(len(rep["checks"]), 6)
        by_name = {c["check"]: c for c in rep["checks"]}
        self.assertFalse(by_name["firefox"]["ok"])
        self.assertFalse(by_name["cdp"]["ok"])
        self.assertIn("edge://inspect", by_name["cdp"]["fix"])
        self.assertFalse(by_name["cookies-files"]["ok"])
        self.assertFalse(by_name["saved-session"]["ok"])
        self.assertTrue(all(c["fix"] for c in rep["checks"]
                            if not c["ok"] and c["check"] != "muse-ai-tab"))

    def test_ok_when_a_session_source_exists(self):
        rc, rep = self._run_doctor(files=[("/tmp/cookies-edge.txt", 4102444800)])
        self.assertEqual(rc, 0)
        self.assertTrue(rep["ok"])
        by_name = {c["check"]: c for c in rep["checks"]}
        self.assertTrue(by_name["cookies-files"]["ok"])

    def test_tab_open_is_a_session_source(self):
        rc, rep = self._run_doctor(
            targets=[(9222, "/devtools/browser/abc", "C:\\Edge")],
            ws_targets=[{"id": "T1", "type": "page", "url": "https://muse.ai/chat"}])
        self.assertEqual(rc, 0)
        self.assertTrue(rep["ok"])
        by_name = {c["check"]: c for c in rep["checks"]}
        self.assertTrue(by_name["muse-ai-tab"]["ok"])
        self.assertIn("1 muse.ai tab", by_name["muse-ai-tab"]["detail"])
