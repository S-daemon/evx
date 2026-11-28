"""Textual pilot tests for `evx app`, with a fake gateway.

No network, no real session: the app gets a FakeGateway injected,
exactly the seam `EvxApp(session, gateway)` provides for tests.
"""
import asyncio
import os
import tempfile
import unittest

from textual.widgets import Button, Input, ListView, Static

from evx.app import EvxApp

NOW = 1794117896000
SESSIONS = [
    {"session_id": None, "title": "Main chat", "is_thread": False,
     "pinned": False, "archived": False, "updated_at_ms": NOW, "unread": 0},
    {"session_id": "t1", "title": "Trip to Lisbon", "is_thread": True,
     "pinned": True, "archived": False, "updated_at_ms": NOW - 7200_000,
     "unread": 2},
    {"session_id": "t2", "title": "Sourdough lab", "is_thread": True,
     "pinned": False, "archived": False, "updated_at_ms": NOW - 86400_000,
     "unread": 0},
    {"session_id": "wa", "title": "WhatsApp", "is_thread": True,
     "pinned": False, "archived": False, "updated_at_ms": NOW, "unread": 0},
    {"session_id": "old", "title": "Archived", "is_thread": True,
     "pinned": False, "archived": True, "updated_at_ms": NOW, "unread": 0},
]


def _ev(seq, name, text, role="assistant"):
    return {"seq": seq, "event_name": name,
            "payload": {"role": role, "display_text": text, "status": "done",
                        "occurred_at_ms": NOW}}


class FakeGateway:
    """A gateway that answers from canned data, in-memory."""

    def __init__(self):
        self.sessions = list(SESSIONS)
        self.histories = {
            None: [_ev(10, "message.user", "Can you plan my week?", "user"),
                   {"seq": 11, "event_name": "message.assistant",
                    "payload": {"role": "assistant",
                                "display_text": "Your week, at a glance",
                                "status": "done", "occurred_at_ms": NOW,
                                "widgets": [{"widget_id": "w1", "kind": "option",
                                             "data": {"options": ["Yes", "Not now"]},
                                             "state": {"data": {}}}]}}],
            "t1": [_ev(5, "message.assistant", "Lisbon in spring?")],
            "t2": [],
        }
        self.sent = []
        self.next_seq = 20

    def call_json(self, method, path_params=None, body=None, query=None,
                  timeout=30):
        if method == "sessions.list":
            return {"sessions": self.sessions}
        if method == "session.start":
            sid = "new-1"
            self.sessions.append(
                {"session_id": sid, "title": None, "is_thread": True,
                 "pinned": False, "archived": False,
                 "updated_at_ms": NOW, "unread": 0})
            self.histories[sid] = []
            return {"session_id": sid}
        if method == "session.rename":
            for s in self.sessions:
                if s["session_id"] == body["session_id"]:
                    s["title"] = body["title"]
            return {"ok": True}
        raise AssertionError(f"unexpected method {method}")

    def chat_history(self, limit=15, session_id=None):
        return list(self.histories.get(session_id, []))

    def last_seq(self, session_id=None):
        evs = self.histories.get(session_id, [])
        return evs[-1]["seq"] if evs else 0

    def send_only(self, text, session_id=None, node_id=None):
        # Like the real server: the message and its reply land in
        # history, and the app's poll picks them up. No on_reply here —
        # the app no longer waits for the reply in the send call.
        self.sent.append((session_id, text))
        self.next_seq += 1
        self.histories.setdefault(session_id, []).append(
            _ev(self.next_seq, "message.user", text, "user"))
        self.next_seq += 1
        self.histories[session_id].append(
            _ev(self.next_seq, "message.assistant", "Reply to: " + text))

    def close(self):
        pass


class AppPilotTests(unittest.IsolatedAsyncioTestCase):
    async def _launch(self):
        app = EvxApp(session=None, gateway=FakeGateway())
        ctx = app.run_test(size=(120, 40))
        pilot = await ctx.__aenter__()
        self.addAsyncCleanup(ctx.__aexit__, None, None, None)
        await self._wait_until(app, lambda: len(
            app.query_one("#chat-list", ListView).children) == 3)
        await self._wait_until(app, lambda: len(
            app.query("#messages Static")) > 0)
        # Let the layout settle before interacting; clicks right after
        # mount can otherwise land on a stale position.
        await pilot.pause()
        await pilot.pause()
        return app, pilot

    async def _wait_until(self, app, pred, tries=40):
        for _ in range(tries):
            if pred():
                return True
            await asyncio.sleep(0.05)
        return pred()

    def _texts(self, app):
        return [str(w.content) for w in app.query("#messages Static")]

    async def test_sidebar_lists_all_chats_main_first(self):
        app, pilot = await self._launch()
        labels = [str(item.children[0].content)
                  for item in app.query_one("#chat-list", ListView).children]
        self.assertEqual(len(labels), 3)  # archived + WhatsApp channel hidden
        self.assertIn("Main chat", labels[0])
        self.assertIn("Trip to Lisbon", labels[1])  # pinned before the rest
        self.assertIn("Sourdough lab", labels[2])
        self.assertFalse(any("WhatsApp" in label for label in labels))
        self.assertIn("2", labels[1])  # unread count
        self.assertTrue(any("Your week, at a glance" in t for t in self._texts(app)))

    async def test_send_reply_appears_via_poll(self):
        app, pilot = await self._launch()
        await pilot.press("h", "o", "l", "a", "enter")
        ok = await self._wait_until(
            app, lambda: (None, "hola") in app._gateway.sent
            and not app._sending)
        self.assertTrue(ok)
        # The send returns at once: the input was never disabled while
        # waiting for the reply (the old freeze).
        self.assertFalse(app.query_one("#input", Input).disabled)
        await app._poll_tick()
        ok = await self._wait_until(
            app, lambda: any("Reply to: hola" in t for t in self._texts(app)))
        self.assertTrue(ok)
        # The widget removal goes through the message pump, so wait for it.
        ok = await self._wait_until(
            app, lambda: len(app.query("#thinking")) == 0)
        self.assertTrue(ok)

    async def test_choice_button_sends_option(self):
        app, pilot = await self._launch()
        ok = await self._wait_until(
            app, lambda: any(str(b.label) == "Yes" for b in app.query("Button")))
        self.assertTrue(ok)
        btn = next(b for b in app.query("Button") if str(b.label) == "Yes")
        await pilot.pause()
        await pilot.click(btn)
        ok = await self._wait_until(
            app, lambda: (None, "Yes") in app._gateway.sent)
        self.assertTrue(ok)
        self.assertTrue(btn.disabled)
        self.assertEqual(btn.variant, "success")

    async def test_switch_chat_by_click(self):
        app, pilot = await self._launch()
        items = app.query_one("#chat-list", ListView).children
        await pilot.click(items[1])
        ok = await self._wait_until(
            app, lambda: any("Lisbon in spring?" in t for t in self._texts(app)))
        self.assertTrue(ok)
        self.assertEqual(app._active_session_id, "t1")

    async def test_tab_toggles_focus(self):
        app, pilot = await self._launch()
        await pilot.press("tab")
        await pilot.pause()
        self.assertIs(app.focused, app.query_one("#chat-list", ListView))
        await pilot.press("tab")
        await pilot.pause()
        self.assertIs(app.focused, app.query_one("#input", Input))

    async def test_stub_tab_and_back(self):
        app, pilot = await self._launch()
        await pilot.click("#tab-feed")
        await pilot.pause()
        self.assertIn("not in evx yet",
                      str(app.query_one("#stub-text", Static).content))
        await pilot.click("#tab-chat")
        await pilot.pause()
        self.assertTrue(any("Your week, at a glance" in t for t in self._texts(app)))

    async def test_help_opens_and_closes(self):
        app, pilot = await self._launch()
        await pilot.press("f1")
        await pilot.pause()
        self.assertEqual(type(app.screen).__name__, "HelpScreen")
        await pilot.press("escape")
        await pilot.pause()
        self.assertEqual(type(app.screen).__name__, "Screen")

    async def test_goto_modal_jumps(self):
        app, pilot = await self._launch()
        await pilot.press("ctrl+k")
        ok = await self._wait_until(
            app, lambda: type(app.screen).__name__ == "GoToScreen")
        self.assertTrue(ok)
        await pilot.press("down", "enter")
        ok = await self._wait_until(
            app, lambda: app._active_session_id == "t1")
        self.assertTrue(ok)

    async def test_poll_consumes_echo_no_duplicate(self):
        app, pilot = await self._launch()
        await pilot.press("h", "o", "l", "a", "enter")
        await self._wait_until(
            app, lambda: (None, "hola") in app._gateway.sent
            and not app._sending)
        # The poll delivers the echo (consumed) and the reply.
        await app._poll_tick()
        ok = await self._wait_until(
            app, lambda: any("Reply to: hola" in t for t in self._texts(app)))
        self.assertTrue(ok)
        echoes = [t for t in self._texts(app) if t.endswith("\nhola")]
        self.assertEqual(len(echoes), 1)  # the echo only, no duplicate

    async def test_new_chat_modal(self):
        app, pilot = await self._launch()
        await pilot.press("ctrl+n")
        ok = await self._wait_until(
            app, lambda: type(app.screen).__name__ == "NewChatScreen")
        self.assertTrue(ok)
        title_input = app.screen.query_one("#new-title", Input)
        title_input.value = "My chat"
        await pilot.press("enter")
        ok = await self._wait_until(
            app, lambda: app._active_session_id == "new-1")
        self.assertTrue(ok)
        self.assertEqual(app._active_title(), "My chat")

    async def test_attach_sends_contents(self):
        app, pilot = await self._launch()
        with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as fh:
            fh.write("print('hello')\n")
            path = fh.name
        try:
            inp = app.query_one("#input", Input)
            inp.value = "/attach " + path
            await pilot.press("enter")
            ok = await self._wait_until(
                app, lambda: any("print('hello')" in t for _, t in app._gateway.sent))
            self.assertTrue(ok)
        finally:
            os.unlink(path)

    async def test_attach_too_big_refused(self):
        app, pilot = await self._launch()
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as fh:
            fh.write("x" * (1_000_001))
            path = fh.name
        try:
            inp = app.query_one("#input", Input)
            inp.value = "/attach " + path
            await pilot.press("enter")
            ok = await self._wait_until(
                app, lambda: any("too big" in t for t in self._texts(app)))
            self.assertTrue(ok)
            self.assertEqual(app._gateway.sent, [])
        finally:
            os.unlink(path)

    async def test_unknown_command(self):
        app, pilot = await self._launch()
        inp = app.query_one("#input", Input)
        inp.value = "/nope"
        await pilot.press("enter")
        ok = await self._wait_until(
            app, lambda: any("Unknown command /nope" in t for t in self._texts(app)))
        self.assertTrue(ok)
