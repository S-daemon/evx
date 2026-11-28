"""Unit tests for the app's pure helpers (no Textual, no network)."""
import unittest
from unittest import mock

from evx.app import (ensure_main_chat, events_to_messages, format_age,
                     format_time, is_channel_session, load_sessions,
                     order_sessions, parse_choices, parse_command,
                     start_session)
from evx.gateway import GatewayError

NOW = 1794117896000


def ev(seq, name, text=None, **payload):
    p = {"display_text": text} if text is not None else {}
    p.update(payload)
    return {"seq": seq, "event_name": name, "payload": p}


class MessageParsingTests(unittest.TestCase):
    def test_user_and_assistant(self):
        msgs = events_to_messages([
            ev(2, "message.assistant", "hi", role="assistant", status="done"),
            ev(1, "message.user", "hello", role="user", status="done"),
        ])
        self.assertEqual([m["seq"] for m in msgs], [1, 2])
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant"])
        self.assertEqual(msgs[0]["text"], "hello")

    def test_skips_other_events_and_empty(self):
        msgs = events_to_messages([
            ev(1, "delta.text_append", "x"),
            ev(2, "message.assistant", "", role="assistant", status="done"),
            ev(3, "message.assistant", None, role="assistant", status="done"),
        ])
        self.assertEqual(msgs, [])

    def test_strips_widget_placeholder(self):
        msgs = events_to_messages([ev(
            1, "message.assistant", "Pick one [[hatch_widget:abc]]",
            role="assistant", status="done")])
        self.assertEqual(msgs[0]["text"], "Pick one")

    def test_choices_and_selected(self):
        widgets = [{"widget_id": "w1", "kind": "option",
                    "data": {"options": ["Yes", "Not now"]},
                    "state": {"data": {"selectedText": "Yes"}}},
                   {"widget_id": "w2", "kind": "text",
                    "data": {"options": ["nope"]}}]
        msgs = events_to_messages([ev(
            1, "message.assistant", "Pick one", role="assistant",
            status="done", widgets=widgets)])
        self.assertEqual(len(msgs[0]["choices"]), 1)
        self.assertEqual(msgs[0]["choices"][0]["options"], ["Yes", "Not now"])
        self.assertEqual(msgs[0]["choices"][0]["selected"], "Yes")

    def test_files_listed(self):
        msgs = events_to_messages([ev(
            1, "message.assistant", "Here it is", role="assistant",
            status="done",
            metadata={"attachments": [{"path": "workspace/poster.png",
                                       "filename": "poster.png",
                                       "mime_type": "image/png"}]})])
        self.assertEqual(msgs[0]["files"],
                         [{"label": "poster.png", "path": "workspace/poster.png"}])

    def test_parse_choices_ignores_non_option(self):
        self.assertEqual(parse_choices({"widgets": [
            {"kind": "text", "data": {"options": ["a"]}}]}), [])
        self.assertEqual(parse_choices({}), [])


class ChannelFilterTests(unittest.TestCase):
    def test_app_names_hidden(self):
        self.assertTrue(is_channel_session({"title": "WhatsApp"}))
        self.assertTrue(is_channel_session({"title": "  messenger  "}))
        self.assertTrue(is_channel_session({"title": "TELEGRAM"}))

    def test_near_misses_kept(self):
        self.assertFalse(is_channel_session({"title": "WhatsApp group"}))
        self.assertFalse(is_channel_session({"title": "My WhatsApp stuff"}))
        self.assertFalse(is_channel_session({"title": "Trip to Lisbon"}))
        self.assertFalse(is_channel_session({"title": None}))
        self.assertFalse(is_channel_session({}))

    def test_load_sessions_hides_channels_and_adds_main(self):
        gw = mock.Mock()
        gw.call_json.return_value = {"sessions": [
            {"session_id": "t1", "title": "Trip", "is_thread": True,
             "pinned": False, "archived": False, "updated_at_ms": NOW},
            {"session_id": "w1", "title": "WhatsApp", "is_thread": True,
             "pinned": False, "archived": False, "updated_at_ms": NOW},
        ]}
        rows = load_sessions(gw)
        self.assertEqual([r.get("session_id") for r in rows], [None, "t1"])
        self.assertEqual(rows[0]["title"], "Main chat")


class MainChatTests(unittest.TestCase):
    def test_synthesized_when_missing(self):
        rows = ensure_main_chat([
            {"session_id": "a", "title": "A", "is_thread": True}])
        self.assertEqual(rows[0]["session_id"], None)
        self.assertEqual(rows[0]["title"], "Main chat")

    def test_not_duplicated_when_present(self):
        given = [{"session_id": None, "title": "Main chat"}]
        self.assertIs(ensure_main_chat(given), given)
        other = [{"session_id": "m", "title": "Main", "is_thread": False}]
        self.assertIs(ensure_main_chat(other), other)


class SessionOrderingTests(unittest.TestCase):
    def test_main_first_then_pinned_then_updated(self):
        rows = order_sessions([
            {"session_id": "a", "title": "A", "pinned": False, "archived": False,
             "updated_at_ms": NOW},
            {"session_id": None, "title": "Main", "pinned": False, "archived": False,
             "updated_at_ms": 1},
            {"session_id": "b", "title": "B", "pinned": True, "archived": False,
             "updated_at_ms": 1},
            {"session_id": "c", "title": "C", "pinned": False, "archived": True,
             "updated_at_ms": NOW + 999},
        ])
        self.assertEqual([r.get("session_id") for r in rows], [None, "b", "a"])


class CommandParsingTests(unittest.TestCase):
    def test_commands(self):
        self.assertEqual(parse_command("/help"), ("help", ""))
        self.assertEqual(parse_command("/new My title"), ("new", "My title"))
        self.assertEqual(parse_command("/OPEN 2"), ("open", "2"))
        self.assertEqual(parse_command("/attach /tmp/x.py"), ("attach", "/tmp/x.py"))
        self.assertIsNone(parse_command("hello"))
        self.assertIsNone(parse_command(""))


class TimeFormattingTests(unittest.TestCase):
    def test_age(self):
        self.assertEqual(format_age(None), "")
        self.assertEqual(format_age(NOW, NOW), "just now")
        self.assertEqual(format_age(NOW - 4 * 60 * 1000, NOW), "4m")
        self.assertEqual(format_age(NOW - 2 * 3600 * 1000, NOW), "2h")
        self.assertEqual(format_age(NOW - 3 * 86400 * 1000, NOW), "3d")

    def test_clock(self):
        self.assertRegex(format_time(NOW), r"^\d{1,2}:\d{2} [AP]M$")


class StartSessionTests(unittest.TestCase):
    def test_start_and_rename(self):
        gw = mock.Mock()
        gw.call_json.side_effect = [
            {"session_id": "s1"}, {"ok": True}]
        res = start_session(gw, "My chat")
        self.assertEqual(res["session_id"], "s1")
        self.assertEqual(gw.call_json.call_args_list[0].args,
                         ("session.start",))
        self.assertEqual(gw.call_json.call_args_list[0].kwargs["body"],
                         {"method": "/api/session/start",
                          "params": {"origin": "fresh", "lifecycle": "persistent"}})
        self.assertEqual(gw.call_json.call_args_list[1].args,
                         ("session.rename",))

    def test_no_title_no_rename(self):
        gw = mock.Mock()
        gw.call_json.return_value = {"session_id": "s1"}
        start_session(gw)
        self.assertEqual(gw.call_json.call_count, 1)

    def test_rename_failure_keeps_id(self):
        gw = mock.Mock()
        gw.call_json.side_effect = [{"session_id": "s1"},
                                    GatewayError(-1, "rename failed")]
        res = start_session(gw, "My chat")
        self.assertEqual(res["session_id"], "s1")
