"""`evx export-cookies`: Netscape cookies.txt from any browser."""
import os
import tempfile
import unittest
from unittest import mock

from evx.__main__ import main
from evx.cookies import load_cookies, write_netscape_cookies

JAR = [
    {"name": "hatch_sess", "value": "SESS1", "domain": ".muse.ai",
     "path": "/", "secure": True, "expires": 4102444800},
    {"name": "datr", "value": "DATR1", "domain": "muse.ai",
     "path": "/", "secure": False, "expires": 0},
]


class WriteNetscapeTests(unittest.TestCase):
    def test_round_trips_through_load_cookies(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cookies.txt")
            write_netscape_cookies(JAR, path)
            header = load_cookies(path)
        self.assertIn("hatch_sess=SESS1", header)
        self.assertIn("datr=DATR1", header)

    def test_file_is_netscape_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "cookies.txt")
            write_netscape_cookies(JAR, path)
            with open(path) as fh:
                lines = fh.read().splitlines()
        self.assertTrue(lines[0].startswith("# Netscape HTTP Cookie File"))
        body = [l for l in lines if l and not l.startswith("#")]
        self.assertEqual(len(body), 2)
        cols = body[0].split("\t")
        self.assertEqual(cols, [".muse.ai", "TRUE", "/", "TRUE", "4102444800",
                                "hatch_sess", "SESS1"])


class ExportCommandTests(unittest.TestCase):
    def test_exports_from_firefox(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "cookies.txt")
            with mock.patch("evx.cookies.read_firefox_cookies",
                            return_value=(JAR, "firefox (abc)")):
                rc = main(["export-cookies", "--browser", "firefox",
                           "--output", out])
            self.assertEqual(rc, 0)
            self.assertIn("hatch_sess=SESS1", load_cookies(out))

    def test_no_session_is_an_error(self):
        jar = [dict(JAR[1])]
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "cookies.txt")
            with mock.patch("evx.cookies.read_firefox_cookies",
                            return_value=(jar, "firefox (abc)")):
                rc = main(["export-cookies", "--browser", "firefox",
                           "--output", out])
            self.assertEqual(rc, 2)
            self.assertFalse(os.path.exists(out))
