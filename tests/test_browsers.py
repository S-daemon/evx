"""Tests for multi-browser cookie reading (Chromium + CDP).

The Chromium decrypt test builds a real encrypted cookie with the
Linux scheme (password "peanuts", PBKDF2-HMAC-SHA1, 1 iteration,
AES-128-CBC, IV = 16 spaces) and checks evx decrypts it back.
No real browser or real account is touched.
"""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from evx import browsers  # noqa: E402
from evx.cookies import CookieError  # noqa: E402

LINUX_KEY = hashlib.pbkdf2_hmac("sha1", b"peanuts", b"saltysalt", 1, 16)


def encrypt_v10(value, host_prefix=False):
    """Encrypt like Chromium on Linux does (v10 prefix, AES-128-CBC)."""
    plain = value.encode()
    if host_prefix:
        plain = hashlib.sha256(b"muse.ai").digest() + plain
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives import padding
        padder = padding.PKCS7(128).padder()
        padded = padder.update(plain) + padder.finalize()
        cipher = Cipher(algorithms.AES(LINUX_KEY), modes.CBC(b" " * 16))
        blob = cipher.encryptor().update(padded) + cipher.encryptor().finalize()
    except ImportError:
        r = subprocess.run(["openssl", "enc", "-aes-128-cbc",
                            "-K", LINUX_KEY.hex(), "-iv", (b" " * 16).hex()],
                           input=plain, capture_output=True, check=True)
        blob = r.stdout
    return b"v10" + blob


def make_chrome_profile(home, name="chrome", value="SESS1", host_prefix=False,
                        expires_s=4102444800):
    """Fake ~/.config/google-chrome/Default/Network/Cookies with one login."""
    dbdir = os.path.join(home, ".config", "Google", "Chrome", "Default", "Network")
    os.makedirs(dbdir, exist_ok=True)
    path = os.path.join(dbdir, "Cookies")
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE cookies (
        host_key TEXT, name TEXT, path TEXT, is_secure INTEGER,
        expires_utc INTEGER, value TEXT, encrypted_value BLOB)""")
    chrome_us = int((expires_s + 11644473600) * 1e6)
    db.execute("INSERT INTO cookies VALUES (?,?,?,?,?,?,?)",
               ("muse.ai", "hatch_sess", "/", 1, chrome_us, "",
                encrypt_v10(value, host_prefix)))
    db.commit()
    db.close()
    return path


class ChromiumReadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.dict(os.environ, {"HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)
        # Linux key path: no secret-tool in the sandbox, so the "peanuts"
        # fallback is used.
        mock.patch("evx.browsers._linux_key", return_value=LINUX_KEY).start()
        self.addCleanup(mock.patch.stopall)

    def test_decrypts_plain_and_host_prefixed(self):
        make_chrome_profile(self.home, value="SESS1")
        jar, source = browsers.read_chromium_cookies("chrome")
        self.assertEqual([c["value"] for c in jar if c["name"] == "hatch_sess"],
                         ["SESS1"])
        self.assertIn("chrome", source)

    def test_decrypts_chromium130_host_prefix(self):
        make_chrome_profile(self.home, value="SESS2", host_prefix=True)
        jar, _ = browsers.read_chromium_cookies("chrome")
        self.assertEqual([c["value"] for c in jar if c["name"] == "hatch_sess"],
                         ["SESS2"])

    def test_ignores_expired_session(self):
        make_chrome_profile(self.home, value="OLD", expires_s=1000)
        with self.assertRaises(CookieError):
            browsers.read_chromium_cookies("chrome")

    def test_no_profile_found(self):
        with self.assertRaises(CookieError):
            browsers.read_chromium_cookies("chrome")


class WindowsLayoutTests(unittest.TestCase):
    def test_finds_profile_and_port_under_user_data(self):
        """Windows layout: profiles live under 'User Data', as does the
        DevToolsActivePort file written when remote debugging is on."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            user_data = os.path.join(tmp, "Microsoft", "Edge", "User Data")
            db_dir = os.path.join(user_data, "Default", "Network")
            os.makedirs(db_dir)
            open(os.path.join(db_dir, "Cookies"), "wb").close()
            with open(os.path.join(user_data, "DevToolsActivePort"), "w") as fh:
                fh.write("9333\nws://127.0.0.1:9333/devtools/browser/1\n")
            with mock.patch("evx.browsers._config_bases", return_value=[tmp]):
                profiles = browsers.chromium_profiles(names=["edge"])
                ports = browsers.devtools_active_ports()
                dirs = browsers._user_data_dirs()
        self.assertEqual(len(profiles), 1)
        self.assertEqual(profiles[0][0], "edge")
        self.assertTrue(profiles[0][2].endswith(
            os.path.join("User Data", "Default", "Network", "Cookies")))
        self.assertEqual(ports, [(9333, user_data)])
        self.assertEqual(dirs, [user_data])


class CdpTests(unittest.TestCase):
    def test_reads_cookies_from_running_browser(self):
        fake_targets = [{"type": "page",
                         "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/1"}]
        fake_ws = mock.Mock()
        fake_ws.recv.side_effect = [
            (json.dumps({"id": 1, "result": {}}), None),
            (json.dumps({"id": 2, "result": {"cookies": [
                {"name": "hatch_sess", "value": "SESS-CDP", "domain": ".muse.ai",
                 "path": "/", "secure": True, "expires": 4102444800},
                {"name": "other", "value": "x", "domain": "example.com",
                 "path": "/", "secure": False, "expires": 4102444800}]}}), None),
        ]
        with mock.patch("curl_cffi.requests.get") as fake_get, \
             mock.patch("curl_cffi.requests.WebSocket", return_value=fake_ws):
            fake_get.return_value.json.return_value = fake_targets
            jar, source = browsers.cdp_get_cookies(port=9222)
        self.assertEqual([c["value"] for c in jar if c["name"] == "hatch_sess"],
                         ["SESS-CDP"])
        self.assertIn("cdp", source)

    def test_no_browser_on_port(self):
        with mock.patch("curl_cffi.requests.get", side_effect=Exception("refused")):
            with self.assertRaises(CookieError):
                browsers.cdp_get_cookies(port=9222)

    def test_error_names_each_host_and_reason(self):
        """A refused connection is not confused with an empty reply."""
        with mock.patch("curl_cffi.requests.get",
                        side_effect=Exception("refused")), \
             mock.patch("evx.browsers._cdp_hosts",
                        return_value=["127.0.0.1"]), \
             mock.patch("evx.browsers.devtools_active_ports",
                        return_value=[]):
            with self.assertRaises(CookieError) as cm:
                browsers.cdp_get_cookies(port=9222)
        self.assertIn("127.0.0.1:9222 (refused)", str(cm.exception))

    def test_falls_back_to_json_list_when_version_404s(self):
        """Some Edge builds 404 /json/version but serve /json/list."""
        fake_targets = [{"type": "page",
                         "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/1"}]
        fake_ws = mock.Mock()
        fake_ws.recv.side_effect = [
            (json.dumps({"id": 1, "result": {}}), None),
            (json.dumps({"id": 2, "result": {"cookies": [
                {"name": "hatch_sess", "value": "SESS-LIST", "domain": ".muse.ai",
                 "path": "/", "secure": True, "expires": 4102444800}]}}), None),
        ]

        def fake_get(url, **kwargs):
            if "/json/version" in url:
                m = mock.Mock()
                m.json.side_effect = ValueError("Expecting value: line 1 column 1 (char 0)")
                return m
            m = mock.Mock()
            m.json.return_value = fake_targets
            return m

        with mock.patch("curl_cffi.requests.get", side_effect=fake_get), \
             mock.patch("curl_cffi.requests.WebSocket", return_value=fake_ws):
            jar, source = browsers.cdp_get_cookies(port=9222)
        self.assertEqual([c["value"] for c in jar if c["name"] == "hatch_sess"],
                         ["SESS-LIST"])

    def test_reads_cookies_via_browser_websocket(self):
        """Both /json/* endpoints 404, but the browser WebSocket works."""
        fake_ws = mock.Mock()
        fake_ws.recv.side_effect = [
            (json.dumps({"id": 1, "result": {"targetInfos": [
                {"id": "T1", "type": "page", "url": "https://muse.ai/chat"}]}}), None),
            (json.dumps({"id": 2, "result": {"sessionId": "S1"}}), None),
            (json.dumps({"id": 3, "result": {}}), None),
            (json.dumps({"id": 4, "result": {"cookies": [
                {"name": "hatch_sess", "value": "SESS-WS", "domain": ".muse.ai",
                 "path": "/", "secure": True, "expires": 4102444800}]}}), None),
            (json.dumps({"id": 5, "result": {}}), None),
        ]
        with mock.patch("evx.browsers.find_cdp_endpoint",
                        side_effect=CookieError("http dead")), \
             mock.patch("evx.browsers.devtools_browser_targets",
                        return_value=[(9222, "/devtools/browser/abc", "C:\\Edge")]), \
             mock.patch("evx.browsers._cdp_hosts",
                        return_value=["127.0.0.1"]), \
             mock.patch("curl_cffi.requests.WebSocket", return_value=fake_ws):
            jar, source = browsers.cdp_get_cookies(port=9222)
        self.assertEqual([c["value"] for c in jar if c["name"] == "hatch_sess"],
                         ["SESS-WS"])
        self.assertIn("browser ws", source)
        # The browser WebSocket URL came from the DevToolsActivePort file.
        ws_url = fake_ws.connect.call_args.args[0]
        self.assertEqual(ws_url, "ws://127.0.0.1:9222/devtools/browser/abc")
        # CDP messages go as TEXT frames, never BINARY (Edge closes on binary).
        from curl_cffi.requests import CurlWsFlag
        for call in fake_ws.send.call_args_list:
            self.assertEqual(call.kwargs.get("flags"), CurlWsFlag.TEXT)

    def test_browser_ws_tolerates_target_without_id(self):
        """A page target listed under targetId (no id) still attaches."""
        fake_ws = mock.Mock()
        fake_ws.recv.side_effect = [
            (json.dumps({"id": 1, "result": {"targetInfos": [
                {"targetId": "T1", "type": "page",
                 "url": "https://muse.ai/chat"}]}}), None),
            (json.dumps({"id": 2, "result": {"sessionId": "S1"}}), None),
            (json.dumps({"id": 3, "result": {}}), None),
            (json.dumps({"id": 4, "result": {"cookies": [
                {"name": "hatch_sess", "value": "SESS-NOID", "domain": ".muse.ai",
                 "path": "/", "secure": True, "expires": 4102444800}]}}), None),
            (json.dumps({"id": 5, "result": {}}), None),
        ]
        with mock.patch("evx.browsers.find_cdp_endpoint",
                        side_effect=CookieError("http dead")), \
             mock.patch("evx.browsers.devtools_browser_targets",
                        return_value=[(9222, "/devtools/browser/abc", "C:\\Edge")]), \
             mock.patch("evx.browsers._cdp_hosts",
                        return_value=["127.0.0.1"]), \
             mock.patch("curl_cffi.requests.WebSocket", return_value=fake_ws):
            jar, _source = browsers.cdp_get_cookies(port=9222)
        self.assertEqual([c["value"] for c in jar if c["name"] == "hatch_sess"],
                         ["SESS-NOID"])
        attach = json.loads(fake_ws.send.call_args_list[1].args[0])
        self.assertEqual(attach["params"]["targetId"], "T1")

    def test_browser_ws_error_names_targets_seen(self):
        """No usable page: the error lists what the browser returned."""
        fake_ws = mock.Mock()
        fake_ws.recv.side_effect = [
            (json.dumps({"id": 1, "result": {"targetInfos": [
                {"type": "page", "url": "https://example.com/"},
                {"type": "page", "url": "https://muse.ai/chat"}]}}), None),
        ]
        with mock.patch("evx.browsers.find_cdp_endpoint",
                        side_effect=CookieError("http dead")), \
             mock.patch("evx.browsers.devtools_browser_targets",
                        return_value=[(9222, "/devtools/browser/abc", "C:\\Edge")]), \
             mock.patch("evx.browsers._cdp_hosts",
                        return_value=["127.0.0.1"]), \
             mock.patch("curl_cffi.requests.WebSocket", return_value=fake_ws):
            with self.assertRaises(CookieError) as cm:
                browsers.cdp_get_cookies(port=9222)
        msg = str(cm.exception)
        self.assertIn("2 targets", msg)
        self.assertIn("example.com", msg)
        self.assertIn("muse.ai", msg)

    def test_error_includes_browser_websocket_reason(self):
        """When the WS fallback also fails, the error says why."""
        fake_ws = mock.Mock()
        fake_ws.connect.side_effect = Exception("ws refused")
        with mock.patch("evx.browsers.find_cdp_endpoint",
                        side_effect=CookieError("http dead")), \
             mock.patch("evx.browsers.devtools_browser_targets",
                        return_value=[(9222, "/devtools/browser/abc", "C:\\Edge")]), \
             mock.patch("evx.browsers._cdp_hosts",
                        return_value=["127.0.0.1"]), \
             mock.patch("curl_cffi.requests.WebSocket", return_value=fake_ws):
            with self.assertRaises(CookieError) as cm:
                browsers.cdp_get_cookies(port=9222)
        msg = str(cm.exception)
        self.assertIn("http dead", msg)
        self.assertIn("browser WebSocket also failed", msg)
        self.assertIn("ws refused", msg)

    def test_discovers_port_from_devtools_active_port(self):
        """9222 silent, but a DevToolsActivePort file says 9333."""
        fake_targets = [{"type": "page",
                         "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/page/1"}]
        fake_ws = mock.Mock()
        fake_ws.recv.side_effect = [
            (json.dumps({"id": 1, "result": {}}), None),
            (json.dumps({"id": 2, "result": {"cookies": [
                {"name": "hatch_sess", "value": "SESS-DAP", "domain": ".muse.ai",
                 "path": "/", "secure": True, "expires": 4102444800}]}}), None),
        ]

        def fake_get(url, **kwargs):
            if ":9333/json/version" in url:
                m = mock.Mock()
                m.json.return_value = {"Browser": "Microsoft Edge/140"}
                return m
            if ":9333/json/list" in url:
                m = mock.Mock()
                m.json.return_value = fake_targets
                return m
            raise Exception("refused")

        with mock.patch("evx.browsers.devtools_active_ports",
                        return_value=[(9333, "C:\\edge-debug")]), \
             mock.patch("curl_cffi.requests.get", side_effect=fake_get), \
             mock.patch("curl_cffi.requests.WebSocket", return_value=fake_ws):
            jar, source = browsers.cdp_get_cookies(port=9222)
        self.assertEqual([c["value"] for c in jar if c["name"] == "hatch_sess"],
                         ["SESS-DAP"])
        self.assertIn("9333", source)

    def test_falls_back_to_windows_host_under_wsl(self):
        """WSL: loopback refused, the Windows host IP answers."""
        fake_targets = [{"type": "page",
                         "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/page/1"}]
        fake_ws = mock.Mock()
        fake_ws.recv.side_effect = [
            (json.dumps({"id": 1, "result": {}}), None),
            (json.dumps({"id": 2, "result": {"cookies": [
                {"name": "hatch_sess", "value": "SESS-WSL", "domain": ".muse.ai",
                 "path": "/", "secure": True, "expires": 4102444800}]}}), None),
        ]
        resolv = mock.mock_open(read_data="nameserver 172.20.0.1\n")
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            if "127.0.0.1" in url:
                raise Exception("refused")
            m = mock.Mock()
            m.json.return_value = fake_targets
            return m

        with mock.patch("builtins.open", resolv), \
             mock.patch("curl_cffi.requests.get", side_effect=fake_get), \
             mock.patch("curl_cffi.requests.WebSocket", return_value=fake_ws):
            jar, source = browsers.cdp_get_cookies(port=9222)
        self.assertEqual([c["value"] for c in jar if c["name"] == "hatch_sess"],
                         ["SESS-WSL"])
        self.assertIn("172.20.0.1", source)
        # The WebSocket URL was rewritten to the host that answered.
        ws_url = fake_ws.connect.call_args.args[0]
        self.assertIn("172.20.0.1", ws_url)
        self.assertTrue(any("127.0.0.1" in u for u in calls))


class ReadAnyTests(unittest.TestCase):
    def test_picks_newest_login(self):
        old = [{"name": "hatch_sess", "value": "OLD", "domain": "muse.ai",
                "path": "/", "secure": True, "expires": 10 ** 8}]
        new = [{"name": "hatch_sess", "value": "NEW", "domain": "muse.ai",
                "path": "/", "secure": True, "expires": 4102444800}]
        with mock.patch("evx.cookies.read_firefox_cookies",
                        return_value=(old, "firefox")), \
             mock.patch("evx.browsers.read_chromium_cookies",
                        return_value=(new, "chrome")), \
             mock.patch("evx.browsers.cdp_get_cookies",
                        side_effect=CookieError("no cdp")):
            jar, source = browsers.read_any_browser()
        self.assertEqual(source, "chrome")
        self.assertEqual(jar[0]["value"], "NEW")

    def test_nothing_anywhere(self):
        with mock.patch("evx.cookies.read_firefox_cookies",
                        side_effect=CookieError("no firefox")), \
             mock.patch("evx.browsers.read_chromium_cookies",
                        side_effect=CookieError("no chromium")), \
             mock.patch("evx.browsers.cdp_get_cookies",
                        side_effect=CookieError("no cdp")):
            with self.assertRaises(CookieError):
                browsers.read_any_browser()


if __name__ == "__main__":
    unittest.main()
