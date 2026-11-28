"""evx app: a full-screen Textual TUI for the PC.

A skin on the engine that already works (`login.py` + `gateway.py`):
sidebar with chats, top tabs, message list, input box, keyboard
shortcuts — like the screenshot J_F sent. See docs/APP-DESIGN.md.

One rule governs the gateway use: exactly one consumer of the
WebSocket. Every gateway call runs through a single worker thread
(`ThreadPoolExecutor(max_workers=1)`); the UI thread never calls the
gateway directly. Sending uses `send_only`, which opens the stream and
returns at once — the reply arrives through the 8-second history poll,
never through a blocking wait: `send_message`'s up-to-300-second wait
froze the input and chat switching for the whole send.
"""
import asyncio
import functools
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor

from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, ListItem, ListView, Static

from .gateway import Gateway, GatewayError, fmt_event

TABS = ["Chat", "Feed", "Goals", "Ideas", "Tasks", "Mail", "Files"]
STUB_TEXT = {
    "Feed": "Feed is not in evx yet — next module.\n\nNothing is fetched or shown here because evx does not read the feed yet.",
    "Goals": "Goals are not in evx yet — next module.\n\nNothing is fetched or shown here because evx does not read goals yet.",
    "Ideas": "Ideas are not in evx yet — next module.\n\nNothing is fetched or shown here because evx does not read ideas yet.",
    "Tasks": "Tasks are not in evx yet — next module.\n\nNothing is fetched or shown here because evx does not read tasks yet.",
    "Mail": "Mail is not in evx yet — next module.\n\nNothing is fetched or shown here because evx does not read mail yet.",
    "Files": "Files are not in evx yet — next module.\n\nNothing is fetched or shown here because evx does not read files yet.",
}
HELP_TEXT = """Keys
  Tab        browse chats (Tab again returns to the input)
  ^K         go anywhere (pick a chat to jump to)
  ^N         new chat
  F1         this help
  Ctrl+C     quit

Commands (type in the input, Enter runs them)
  /help            this help
  /new [title]     start a new chat
  /chats           focus the chat list
  /open <n>        open the nth chat in the sidebar
  /main            switch to the main chat
  /history         reload the current chat's history
  /clear           clear the message list
  /attach <path>   send a file's contents as text
  /login           the app cannot log in by itself (run `evx login`)
  /quit, /exit     quit the app

Files: evx sends a file's contents as text, like `evx send --file`.
Real file attachments are not supported yet (no upload route in the
gateway table); see docs/APP-DESIGN.md.
"""
MAX_ATTACH_BYTES = 1_000_000

_WIDGET_RE = re.compile(r"[ \t]*\[\[?hatch_widget:[^\]\s]+\]\]?")
_UPLOAD_RE = re.compile(r"[ \t]*\[(?:image|video|audio|file|document):[^\]\s]+ [^\]]+\]")


def now_ms():
    return int(time.time() * 1000)


def format_time(at_ms):
    """'2:02 PM' from an epoch-ms timestamp (now when missing)."""
    if not at_ms:
        at_ms = now_ms()
    return time.strftime("%I:%M %p", time.localtime(at_ms / 1000)).lstrip("0")


def format_age(updated_at_ms, now=None):
    """Relative age like the screenshot: '4m', '2h', '1d'."""
    if not updated_at_ms:
        return ""
    diff = max(0, ((now if now is not None else now_ms()) - updated_at_ms) / 1000)
    if diff < 60:
        return "just now"
    if diff < 3600:
        return f"{int(diff // 60)}m"
    if diff < 86400:
        return f"{int(diff // 3600)}h"
    return f"{int(diff // 86400)}d"


def _role(event_name, payload):
    role = (payload or {}).get("role") or event_name or ""
    if role in ("user", "message.user"):
        return "user"
    if role in ("assistant", "message.assistant"):
        return "assistant"
    return "assistant" if "assistant" in role else "user"


def parse_choices(payload):
    """Option widgets (quick replies) from a history event payload."""
    rows = []
    for w in (payload or {}).get("widgets") or []:
        if not isinstance(w, dict) or w.get("kind") != "option":
            continue
        opts = [o for o in (w.get("data") or {}).get("options") or []
                if isinstance(o, str) and o]
        if not opts:
            continue
        picked = ((w.get("state") or {}).get("data") or {}).get("selectedText")
        rows.append({"id": w.get("widget_id"), "options": opts,
                     "selected": picked if isinstance(picked, str) else None})
    return rows


def event_files(payload):
    """Files attached to a message (user uploads / presented files)."""
    rows = []
    meta = (payload or {}).get("metadata") if isinstance((payload or {}).get("metadata"), dict) else {}
    for a in meta.get("attachments") or []:
        if not isinstance(a, dict) or not a.get("path"):
            continue
        rows.append({"label": a.get("filename") or a["path"], "path": a["path"]})
    data = (payload or {}).get("data") if isinstance((payload or {}).get("data"), dict) else {}
    for key, val in data.items():
        items = val if isinstance(val, list) else [val]
        for item in items:
            if not isinstance(item, dict):
                continue
            path = item.get("path") or (item.get("variants") or {}).get("original")
            if not path or not (path.startswith("sandbox://") or "/media/raw/" in path):
                continue
            if item.get("missing"):
                continue
            rows.append({"label": item.get("label") or path, "path": path})
    return rows


def events_to_messages(events):
    """History events -> renderable messages, in seq order.

    Only message.user / message.assistant events with text, choices or
    files become messages. Widget placeholders are stripped from the
    text, like the reference does.
    """
    out = []
    for ev in sorted(events, key=lambda e: e.get("seq", 0)):
        if ev.get("event_name") not in ("message.user", "message.assistant"):
            continue
        p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        text = _WIDGET_RE.sub("", _UPLOAD_RE.sub("",
                p.get("display_text") or p.get("content") or "")).strip()
        choices = parse_choices(p)
        files = event_files(p)
        if not text and not choices and not files:
            continue
        out.append({"seq": ev.get("seq"), "role": _role(ev.get("event_name"), p),
                    "message_id": p.get("message_id") or ev.get("message_id"),
                    "text": text, "at_ms": p.get("occurred_at_ms") or
                    p.get("display_text_updated_at_ms"),
                    "choices": choices, "files": files})
    return out


def order_sessions(sessions):
    """Main chat first, then pinned, then updated desc; archived hidden."""
    rows = [s for s in sessions if not s.get("archived")]
    return sorted(rows, key=lambda s: (
        0 if s.get("session_id") is None else 1,
        0 if s.get("pinned") else 1,
        -(s.get("updated_at_ms") or 0)))


# Read-only app channels (WhatsApp, Messenger, ...) show up in
# sessions.list but cannot be chatted with from evx, so the sidebar
# hides them. The server gives no channel marker in the session data
# the reference documents, so this matches the title: only a session
# whose whole title is an app name is hidden ("WhatsApp group" stays).
CHANNEL_APP_NAMES = frozenset({
    "whatsapp", "messenger", "instagram", "facebook", "telegram",
    "signal", "discord", "slack", "threads", "wechat", "line",
    "viber", "skype", "teams",
})


def is_channel_session(session):
    """True when the session is a read-only app channel, not a chat."""
    title = (session.get("title") or "").strip().lower()
    return title in CHANNEL_APP_NAMES


def ensure_main_chat(sessions):
    """Make sure the main chat is listed first.

    sessions.list does not always return the main chat (it is implicit,
    session_id None), so the sidebar synthesizes it when missing.
    A returned main entry counts as present whether it carries
    session_id None or is_thread False.
    """
    for s in sessions:
        if s.get("session_id") is None or s.get("is_thread") is False:
            return sessions
    return [{"session_id": None, "title": "Main chat", "is_thread": False,
             "pinned": False, "archived": False,
             "updated_at_ms": 0}] + list(sessions)


def parse_command(text):
    """('/help', '') from '/help'; None when the text is not a command."""
    if not text.startswith("/"):
        return None
    parts = text[1:].split(None, 1)
    return (parts[0].lower(), parts[1] if len(parts) > 1 else "")


def load_sessions(gw):
    """All chats, main + threads, ordered for the sidebar.

    Read-only app channels are hidden; the main chat is always first,
    synthesized when the server does not list it.
    """
    d = gw.call_json("sessions.list")
    sessions = [s for s in d.get("sessions", [])
                if not is_channel_session(s)]
    return order_sessions(ensure_main_chat(sessions))


def start_session(gw, title=None):
    """Start a new chat; rename it when a title was given.

    The server ignores a title on start, so the rename runs after.
    A failed rename must not hide the new chat's id.
    """
    res = gw.call_json("session.start", body={
        "method": "/api/session/start",
        "params": {"origin": "fresh", "lifecycle": "persistent"}})
    sid = res.get("session_id") or res.get("id")
    if title and sid:
        try:
            gw.call_json("session.rename", body={"session_id": sid, "title": title})
            res["title"] = title
        except (GatewayError, TimeoutError):
            pass
    return res


def _message_text(msg):
    text = Text.assemble(
        (("Muse" if msg["role"] == "assistant" else
          "You" if msg["role"] == "user" else "evx") +
         "  " + format_time(msg.get("at_ms")) + "\n", "bold"),
        msg.get("text") or "")
    for f in msg.get("files") or []:
        text.append(f"\nAttached file: {f.get('label')} ({f.get('path')})")
    return text


class ChatInput(Input):
    """The message input.

    `Input` binds ^K to delete-to-end-of-line, which would swallow the
    app's go-anywhere key. This subclass rebinds ^K to the app's
    go-to action instead; every other Input key stays as-is.
    """

    BINDINGS = [("ctrl+k", "go_to", "Go anywhere")]

    def action_go_to(self) -> None:
        self.app.action_go_to()


class ChatItem(ListItem):
    """One row in the sidebar chat list."""

    def __init__(self, session):
        title = session.get("title") or ("Main chat" if session.get("session_id") is None
                                          else "Untitled chat")
        label = title
        age = format_age(session.get("updated_at_ms"))
        if age:
            label += f"  {age}"
        if session.get("unread"):
            label += f"  • {session['unread']}"
        super().__init__(Label(label))
        self.session = session
        self.session_id = session.get("session_id")


class ChoiceButton(Button):
    """One option of a quick-reply widget; sends its text on press."""

    def __init__(self, label, widget_id):
        super().__init__(label)
        self.option_text = label
        self.widget_id = widget_id


class HelpScreen(ModalScreen):
    BINDINGS = [("escape", "dismiss", "Dismiss")]

    def compose(self) -> ComposeResult:
        with Vertical(id="help-dialog"):
            yield Static("evx app — keys and commands", classes="modal-title")
            yield Static(HELP_TEXT, id="help-text")
            yield Button("Close", id="help-close", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "help-close":
            self.dismiss()


class GoToScreen(ModalScreen):
    """^K: pick a chat to jump to. Dismisses with the session dict."""

    BINDINGS = [("escape", "dismiss", "Dismiss")]

    def __init__(self, sessions):
        super().__init__()
        self._sessions = sessions

    def compose(self) -> ComposeResult:
        with Vertical(id="goto-dialog"):
            yield Static("Go to chat  (Esc to cancel)", classes="modal-title")
            with ListView(id="goto-list"):
                for s in self._sessions:
                    yield ChatItem(s)

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        self.dismiss(event.item.session)


class NewChatScreen(ModalScreen):
    """^N: title for the new chat. Dismisses with the title ('' = untitled)."""

    BINDINGS = [("escape", "dismiss", "Dismiss")]

    def compose(self) -> ComposeResult:
        with Vertical(id="new-dialog"):
            yield Static("New chat", classes="modal-title")
            yield Input(placeholder="Chat title (optional)", id="new-title")
            yield Button("Create", id="new-create", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#new-title", Input).focus()

    def _create(self) -> None:
        self.dismiss(self.query_one("#new-title", Input).value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "new-title":
            self._create()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "new-create":
            self._create()


class AttachScreen(ModalScreen):
    """Attach a file. Dismisses with the path. Contents go as text."""

    BINDINGS = [("escape", "dismiss", "Dismiss")]

    def compose(self) -> ComposeResult:
        with Vertical(id="attach-dialog"):
            yield Static("Attach a file", classes="modal-title")
            yield Static("The file's contents are sent as text, like "
                         "`evx send --file`. Real file attachments are not "
                         "supported yet (up to 1 MB).", classes="modal-note")
            yield Input(placeholder="Path to the file", id="attach-path")
            yield Button("Send as text", id="attach-send", variant="primary")

    def on_mount(self) -> None:
        self.query_one("#attach-path", Input).focus()

    def _send(self) -> None:
        self.dismiss(self.query_one("#attach-path", Input).value)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "attach-path":
            self._send()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "attach-send":
            self._send()


class EvxApp(App):
    """The full-screen app. `session` is a LoginSession from `evx login`.

    Pass `gateway` (a Gateway, or a fake in tests) to skip connecting.
    """

    TITLE = "evx"
    CSS = """
    #app { height: 100%; }
    #topbar { height: 3; background: $surface; }
    #logo { width: auto; padding: 1 1; content-align: left middle; }
    #tabs { width: 1fr; }
    #tabs Button { margin: 0 1 0 0; }
    #status { width: auto; padding: 1 1; color: $text-muted; content-align: right middle; }
    #body { height: 1fr; }
    #sidebar { width: 28; border-right: solid $primary; }
    #chats-heading { padding: 0 1; color: $text-muted; }
    #chat-list { height: 1fr; }
    #content { width: 1fr; }
    #messages { height: 1fr; }
    #messages .message { margin: 0 1; padding: 0 1; }
    #messages .thinking { margin: 0 1; padding: 0 1; color: $text-muted; }
    #messages .choices { height: auto; margin: 0 1 1 2; }
    #messages .choices Button { margin: 0 1 0 0; }
    #input-row { height: 3; }
    #input { width: 1fr; }
    #footer { height: 1; padding: 0 1; color: $text-muted; }
    #help-dialog, #goto-dialog, #new-dialog, #attach-dialog {
        width: 64; height: auto; max-height: 90%;
        border: solid $primary; background: $surface; padding: 1;
    }
    .modal-title { padding: 0 0 1 0; }
    .modal-note { color: $text-muted; padding: 0 0 1 0; }
    """

    BINDINGS = [
        ("ctrl+c", "quit", "Quit"),
        ("ctrl+q", "quit", "Quit"),
        ("ctrl+k", "go_to", "Go anywhere"),
        ("ctrl+n", "new_chat", "New chat"),
        ("f1", "help", "Help"),
    ]

    def __init__(self, session=None, gateway=None):
        super().__init__()
        self._session = session
        self._gateway = gateway
        self._executor = None
        self._sessions = []
        self._active_session_id = None
        self._open_gen = 0
        self._last_seq = 0
        self._sending = False
        self._polling = False
        self._thinking = False
        self._thinking_since = None
        self._pending_echoes = []
        self._choice_rows = {}
        self._tab = "Chat"

    # -- layout ------------------------------------------------------------
    def compose(self) -> ComposeResult:
        with Vertical(id="app"):
            with Horizontal(id="topbar"):
                yield Static("◆ muse", id="logo")
                with Horizontal(id="tabs"):
                    for tab in TABS:
                        yield Button(tab, id=f"tab-{tab.lower()}",
                                     variant="primary" if tab == "Chat" else "default",
                                     classes="tab")
                yield Static("connecting…", id="status")
            with Horizontal(id="body"):
                with Vertical(id="sidebar"):
                    yield Static("CHATS", id="chats-heading")
                    yield Button("+ new", id="new-chat")
                    yield ListView(id="chat-list")
                with Vertical(id="content"):
                    with Vertical(id="chat-view"):
                        yield VerticalScroll(id="messages")
                        with Horizontal(id="input-row"):
                            yield ChatInput(placeholder="Message your Muse", id="input")
                            yield Button("Attach", id="attach")
                            yield Button("Send", id="send-btn")
                    with Vertical(id="stub-view"):
                        yield Static("", id="stub-text")
            yield Static("Tab browse chats · ^K go anywhere · / commands · "
                         "^N new chat · F1 help", id="footer")

    async def on_mount(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="evx-gw")
        self.query_one("#stub-view").display = False
        self.query_one("#input", Input).focus()
        if self._gateway is not None:
            self._set_status("online")
            await self._refresh_sessions()
            await self._open_chat(None)
        else:
            await self._connect()
        self.set_interval(8, self._poll_tick)

    async def on_unmount(self) -> None:
        if self._gateway is not None:
            self._gateway.close()
        if self._executor is not None:
            self._executor.shutdown(wait=False)

    # -- gateway access (single worker thread) ------------------------------
    async def _gw_call(self, fn, *args):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor, functools.partial(fn, *args))

    async def _connect(self) -> None:
        self._set_status("connecting…")
        try:
            self._gateway = await self._gw_call(Gateway, self._session)
        except TimeoutError as e:
            self._set_status("offline")
            self._append_system(f"Could not reach the gateway: {e}. "
                                "Check `evx status`, then restart the app.")
            return
        except Exception as e:  # noqa: BLE001 - connection/handshake errors
            self._set_status("offline")
            self._append_system(f"Could not connect: {e}. "
                                "Check `evx status`, then restart the app.")
            return
        self._set_status("online")
        await self._refresh_sessions()
        await self._open_chat(None)

    def _set_status(self, text: str) -> None:
        title = self._active_title()
        self.query_one("#status", Static).update(
            f"{title} · {text}" if title else text)

    def _active_title(self):
        for s in self._sessions:
            if s.get("session_id") == self._active_session_id:
                return s.get("title") or "Main chat"
        return "Main chat" if self._active_session_id is None else ""

    # -- chats ---------------------------------------------------------------
    async def _refresh_sessions(self) -> None:
        try:
            self._sessions = await self._gw_call(load_sessions, self._gateway)
        except (GatewayError, TimeoutError) as e:
            self.notify(f"Could not list chats: {e}", severity="error")
            return
        view = self.query_one("#chat-list", ListView)
        view.clear()
        for s in self._sessions:
            view.append(ChatItem(s))

    async def _open_chat(self, session_id) -> None:
        # A newer open supersedes this one: a click during the initial
        # history load must not overwrite the chat the user just picked.
        self._open_gen += 1
        gen = self._open_gen
        self._active_session_id = session_id
        self._pending_echoes = []
        self._set_thinking(False)
        self._set_status("online")
        container = self.query_one("#messages", VerticalScroll)
        container.remove_children()
        self._last_seq = 0
        try:
            events = await self._gw_call(
                self._gateway.chat_history, 40, session_id)
        except (GatewayError, TimeoutError) as e:
            if gen == self._open_gen:
                self._append_system(f"Could not load this chat: {e}")
            return
        if gen != self._open_gen:
            return
        for msg in events_to_messages(events):
            self._append_message(msg)
        if events:
            self._last_seq = max(e.get("seq", 0) for e in events)
        self._scroll_to_end()

    async def _create_chat(self, title) -> None:
        try:
            res = await self._gw_call(start_session, self._gateway,
                                      title or None)
        except (GatewayError, TimeoutError) as e:
            self.notify(f"Could not start a chat: {e}", severity="error")
            return
        sid = res.get("session_id") or res.get("id")
        await self._refresh_sessions()
        await self._open_chat(sid)

    # -- messages -------------------------------------------------------------
    def _append_message(self, msg) -> None:
        container = self.query_one("#messages", VerticalScroll)
        container.mount(Static(_message_text(msg), classes="message " + msg["role"]))
        buttons = []
        for ch in msg.get("choices") or []:
            for opt in ch["options"]:
                btn = ChoiceButton(opt, ch["id"])
                if ch.get("selected") == opt:
                    btn.variant = "success"
                    btn.disabled = True
                buttons.append(btn)
                self._choice_rows.setdefault(ch["id"], []).append(btn)
        if buttons:
            container.mount(Horizontal(*buttons, classes="choices"))
        self._scroll_to_end()

    def _append_system(self, text) -> None:
        self._append_message({"seq": None, "role": "system", "text": text,
                              "at_ms": now_ms(), "choices": [], "files": []})

    def _scroll_to_end(self) -> None:
        try:
            self.query_one("#messages", VerticalScroll).scroll_end(animate=False)
        except Exception:  # noqa: BLE001 - widget gone during shutdown
            pass

    def _set_thinking(self, on) -> None:
        self._thinking = on
        self._thinking_since = time.monotonic() if on else None
        if on:
            self.query_one("#messages", VerticalScroll).mount(
                Static("Muse is thinking…", id="thinking", classes="thinking"))
        else:
            for w in self.query("#thinking"):
                w.remove()
        self._scroll_to_end()

    async def _poll_tick(self) -> None:
        if self._gateway is None or self._sending or self._polling:
            return
        # The reply never came: stop spinning so the user is not left
        # staring at "thinking" forever; the reply may still arrive.
        if self._thinking and self._thinking_since is not None and \
                time.monotonic() - self._thinking_since > 120:
            self._set_thinking(False)
            self._append_system("(still no reply — it may arrive shortly; "
                                "you can keep writing)")
        self._polling = True
        try:
            events = await self._gw_call(
                self._gateway.chat_history, 15, self._active_session_id)
        except (GatewayError, TimeoutError):
            return
        finally:
            self._polling = False
        for msg in events_to_messages(events):
            seq = msg.get("seq") or 0
            if seq <= self._last_seq:
                continue
            self._last_seq = max(self._last_seq, seq)
            # The user's own sent message comes back in history; the
            # local echo already shows it, so consume one pending echo.
            if msg["role"] == "user" and msg["text"] in self._pending_echoes:
                self._pending_echoes.remove(msg["text"])
                continue
            self._append_message(msg)
            if msg["role"] == "assistant":
                self._set_thinking(False)

    # -- sending ---------------------------------------------------------------
    async def _send_text(self, text) -> None:
        # Send-only: `send_only` opens the stream and returns at once, so
        # the input stays live and chats stay switchable while the reply
        # is on its way; the 8-second poll delivers it. The old path
        # waited here for the reply (up to 300 s) with the input disabled,
        # which froze the app.
        if self._sending or self._gateway is None:
            return
        self._sending = True
        self._append_message({"seq": None, "role": "user", "text": text,
                              "at_ms": now_ms(), "choices": [], "files": []})
        self._pending_echoes.append(text)
        self._set_thinking(True)
        try:
            await self._gw_call(self._gateway.send_only, text,
                                self._active_session_id)
        except (GatewayError, TimeoutError) as e:
            self._set_thinking(False)
            self._append_system(f"Send failed: {e}")
        finally:
            self._sending = False

    async def _attach_file(self, path) -> None:
        try:
            size = os.path.getsize(path)
        except OSError as e:
            self._append_system(f"Could not read {path}: {e}")
            return
        if size > MAX_ATTACH_BYTES:
            self._append_system(f"{path} is too big ({size} bytes) — the app "
                                "sends files as text, up to 1 MB.")
            return
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                contents = fh.read()
        except OSError as e:
            self._append_system(f"Could not read {path}: {e}")
            return
        self._append_system(f"Sending {os.path.basename(path)} as text "
                            "(real attachments are not supported yet).")
        await self._send_text(contents)

    # -- commands ----------------------------------------------------------------
    async def _handle_command(self, text) -> None:
        cmd, args = parse_command(text)
        if cmd == "help":
            self.push_screen(HelpScreen())
        elif cmd == "new":
            self.push_screen(NewChatScreen(), self._on_new_chat_result)
        elif cmd == "chats":
            self.query_one("#chat-list", ListView).focus()
        elif cmd == "open":
            try:
                n = int(args)
                session = self._sessions[n - 1]
            except (ValueError, IndexError):
                self._append_system(f"/open needs a chat number (1–{len(self._sessions)})")
            else:
                await self._open_chat(session.get("session_id"))
        elif cmd == "main":
            await self._open_chat(None)
        elif cmd == "history":
            await self._open_chat(self._active_session_id)
        elif cmd == "clear":
            self.query_one("#messages", VerticalScroll).remove_children()
        elif cmd == "attach":
            if args:
                await self._attach_file(args)
            else:
                self.push_screen(AttachScreen(), self._on_attach_result)
        elif cmd == "login":
            self._append_system("evx app cannot log in by itself — run "
                                "`evx login` in a terminal, then restart the app.")
        elif cmd in ("quit", "exit"):
            self.exit()
        else:
            self._append_system(f"Unknown command /{cmd} — type /help for the list.")

    def _submit_input(self) -> None:
        inp = self.query_one("#input", Input)
        text = inp.value
        inp.value = ""
        if not text.strip():
            return
        if text.startswith("/"):
            self.run_worker(self._handle_command(text))
        else:
            self.run_worker(self._send_text(text))

    # -- tabs ----------------------------------------------------------------------
    def _switch_tab(self, name) -> None:
        self._tab = name
        for tab in TABS:
            self.query_one(f"#tab-{tab.lower()}", Button).variant = (
                "primary" if tab == name else "default")
        chat_view = self.query_one("#chat-view")
        stub_view = self.query_one("#stub-view")
        if name == "Chat":
            chat_view.display = True
            stub_view.display = False
            self.query_one("#input", Input).focus()
        else:
            chat_view.display = False
            stub_view.display = True
            self.query_one("#stub-text", Static).update(STUB_TEXT[name])

    # -- actions ---------------------------------------------------------------------
    def _modal_open(self) -> bool:
        return isinstance(self.screen, ModalScreen)

    def _on_goto_result(self, result) -> None:
        if isinstance(result, dict):
            self.run_worker(self._open_chat(result.get("session_id")))

    def _on_new_chat_result(self, title) -> None:
        if title is not None:
            self.run_worker(self._create_chat(title))

    def _on_attach_result(self, path) -> None:
        if path:
            self.run_worker(self._attach_file(path))

    def action_focus_next(self) -> None:
        # Tab is bound to focus_next by the Screen, so it wins over an
        # app-level Tab binding. In the main screen Tab means "browse
        # chats"; inside a modal it cycles as usual.
        if self._modal_open():
            super().action_focus_next()
        else:
            self.action_focus_chats()

    def action_focus_chats(self) -> None:
        if self._modal_open():
            return
        view = self.query_one("#chat-list", ListView)
        if self.focused is view:
            self.query_one("#input", Input).focus()
        else:
            view.focus()

    def action_go_to(self) -> None:
        if self._modal_open() or not self._sessions:
            return
        self.push_screen(GoToScreen(self._sessions), self._on_goto_result)

    def action_new_chat(self) -> None:
        if self._modal_open():
            return
        self.push_screen(NewChatScreen(), self._on_new_chat_result)

    def action_help(self) -> None:
        if self._modal_open():
            return
        self.push_screen(HelpScreen())

    # -- widget events ------------------------------------------------------------------
    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "input":
            return
        text = event.value
        event.input.value = ""
        if not text.strip():
            return
        if text.startswith("/"):
            await self._handle_command(text)
        else:
            await self._send_text(text)

    async def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.list_view.id == "chat-list":
            await self._open_chat(event.item.session_id)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        btn = event.button
        if isinstance(btn, ChoiceButton):
            for b in self._choice_rows.get(btn.widget_id, []):
                b.disabled = True
            btn.variant = "success"
            self.run_worker(self._send_text(btn.option_text))
        elif btn.id == "new-chat":
            self.push_screen(NewChatScreen(), self._on_new_chat_result)
        elif btn.id == "attach":
            self.push_screen(AttachScreen(), self._on_attach_result)
        elif btn.id == "send-btn":
            self._submit_input()
        elif btn.id and btn.id.startswith("tab-"):
            self._switch_tab(btn.id[4:].capitalize())
