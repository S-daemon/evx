"""Tests for `evx send` (the CLI command, not the gateway itself)."""
import io
import contextlib
import unittest
from unittest import mock

from evx.__main__ import main
from evx.gateway import GatewayError
from evx.login import AuthError


class SendCommandTests(unittest.TestCase):
    def _run(self, argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(argv)
        return rc, buf.getvalue()

    def test_no_text_and_no_file(self):
        rc, _out = self._run(["send"])
        self.assertEqual(rc, 2)

    def test_missing_file(self):
        rc, _out = self._run(["send", "--file", "/nonexistent/notes.md"])
        self.assertEqual(rc, 2)

    def test_no_saved_session(self):
        with mock.patch("evx.__main__.login_from_file",
                        side_effect=AuthError("no cookies")):
            rc, _out = self._run(["send", "hola"])
        self.assertEqual(rc, 2)

    def _mock_gateway(self, replies):
        gw = mock.Mock()

        def _send(text, **kw):
            for r in replies:
                kw["on_reply"](r)
            return replies
        gw.send_message.side_effect = _send
        return gw

    def test_prints_reply(self):
        gw = self._mock_gateway([{"seq": 11, "text": "hola, J_F"}])
        with mock.patch("evx.__main__.login_from_file",
                        return_value=mock.Mock()), \
             mock.patch("evx.gateway.Gateway", return_value=gw):
            rc, out = self._run(["send", "hola"])
        self.assertEqual(rc, 0)
        self.assertIn("Muse: hola, J_F", out)
        gw.send_message.assert_called_once()
        self.assertEqual(gw.send_message.call_args[0][0], "hola")
        gw.close.assert_called_once()

    def test_file_contents_become_the_message(self):
        import tempfile
        import os
        gw = self._mock_gateway([{"seq": 11, "text": "ok"}])
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
            fh.write("revisa este archivo")
            path = fh.name
        try:
            with mock.patch("evx.__main__.login_from_file",
                            return_value=mock.Mock()), \
                 mock.patch("evx.gateway.Gateway", return_value=gw):
                rc, _out = self._run(["send", "--file", path])
        finally:
            os.unlink(path)
        self.assertEqual(rc, 0)
        self.assertEqual(gw.send_message.call_args[0][0], "revisa este archivo")

    def test_no_reply_is_a_timeout(self):
        gw = self._mock_gateway([])
        with mock.patch("evx.__main__.login_from_file",
                        return_value=mock.Mock()), \
             mock.patch("evx.gateway.Gateway", return_value=gw):
            rc, _out = self._run(["send", "hola", "--wait", "5"])
        self.assertEqual(rc, 4)

    def test_gateway_error(self):
        gw = mock.Mock()
        gw.send_message.side_effect = GatewayError(403, "nope")
        with mock.patch("evx.__main__.login_from_file",
                        return_value=mock.Mock()), \
             mock.patch("evx.gateway.Gateway", return_value=gw):
            rc, _out = self._run(["send", "hola"])
        self.assertEqual(rc, 3)
        gw.close.assert_called_once()

    def test_connect_timeout(self):
        with mock.patch("evx.__main__.login_from_file",
                        return_value=mock.Mock()), \
             mock.patch("evx.gateway.Gateway",
                        side_effect=TimeoutError("gateway connect timed out")):
            rc, _out = self._run(["send", "hola"])
        self.assertEqual(rc, 4)


class SessionsCommandTests(unittest.TestCase):
    def _run(self, argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(argv)
        return rc, buf.getvalue()

    def test_prints_raw_list(self):
        gw = mock.Mock()
        gw.call_json.return_value = {"sessions": [
            {"session_id": None, "title": "Main chat"},
            {"session_id": "w1", "title": "WhatsApp"}]}
        with mock.patch("evx.__main__.login_from_file",
                        return_value=mock.Mock()), \
             mock.patch("evx.gateway.Gateway", return_value=gw):
            rc, out = self._run(["sessions"])
        self.assertEqual(rc, 0)
        self.assertIn("WhatsApp", out)  # raw dump shows hidden channels too
        gw.close.assert_called_once()

    def test_no_saved_session(self):
        with mock.patch("evx.__main__.login_from_file",
                        side_effect=AuthError("no cookies")):
            rc, _out = self._run(["sessions"])
        self.assertEqual(rc, 2)
