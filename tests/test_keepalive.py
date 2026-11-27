"""Tests for evx keepalive: open muse.ai once, then renew the session.

The browser is always mocked — no window is ever opened in tests.
"""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from evx import keepalive as ka  # noqa: E402


class KeepaliveTests(unittest.TestCase):
    def setUp(self):
        mock.patch("evx.keepalive.notify", return_value=False).start()
        self.addCleanup(mock.patch.stopall)

    def test_uses_cdp_when_browser_is_running(self):
        refresh = mock.Mock(return_value={"ok": True, "days_left": 20})
        with mock.patch("evx.keepalive.cdp_available", return_value=True), \
             mock.patch("evx.keepalive.open_via_cdp",
                        return_value={"method": "cdp"}) as opener:
            rep = ka.keepalive(wait_s=1, refresh_fn=refresh)
        opener.assert_called_once()
        self.assertEqual(rep["opened"]["method"], "cdp")
        self.assertEqual(rep["refresh"]["days_left"], 20)

    def test_falls_back_to_headless_when_no_browser(self):
        refresh = mock.Mock(return_value={"ok": True})
        with mock.patch("evx.keepalive.cdp_available", return_value=False), \
             mock.patch("evx.keepalive.open_headless",
                        return_value={"method": "headless"}) as opener:
            rep = ka.keepalive(wait_s=1, refresh_fn=refresh)
        opener.assert_called_once()
        self.assertEqual(rep["opened"]["method"], "headless")

    def test_fails_when_neither_way_works(self):
        refresh = mock.Mock(return_value={"ok": True})
        with mock.patch("evx.keepalive.cdp_available", return_value=False), \
             mock.patch("evx.keepalive.open_headless",
                        side_effect=ka.KeepaliveError("no chrome")):
            with self.assertRaises(ka.KeepaliveError):
                ka.keepalive(wait_s=1, refresh_fn=refresh)
        refresh.assert_not_called()

    def test_headless_uses_the_real_user_data_dir(self):
        db_path = "/home/u/.config/google-chrome/Default/Network/Cookies"
        with mock.patch("evx.keepalive.cdp_available", return_value=False), \
             mock.patch("evx.browsers.chromium_profiles",
                        return_value=[("chrome", "Default", db_path)]), \
             mock.patch("evx.keepalive.chrome_binaries",
                        return_value=[("/usr/bin/google-chrome", "google-chrome")]), \
             mock.patch("subprocess.run") as run:
            run.return_value.returncode = 0
            ka.open_headless(wait_s=5)
        cmd = run.call_args.args[0]
        self.assertIn("--user-data-dir=/home/u/.config/google-chrome", cmd)
        self.assertIn("--headless=new", cmd)

    def test_units_and_cron_line(self):
        service, timer = ka.systemd_units("/usr/bin/python3")
        self.assertIn("evx keepalive", service)
        self.assertIn("OnUnitActiveSec=3d", timer)
        line = ka.cron_line("/usr/bin/python3")
        self.assertIn("*/3", line)
        self.assertIn("evx keepalive", line)


if __name__ == "__main__":
    unittest.main()
