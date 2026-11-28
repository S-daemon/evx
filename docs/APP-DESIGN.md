# evx app — design: a full Textual TUI for the PC

`evx app` is a full-screen terminal app like the screenshot J_F sent:
sidebar with chats, top tabs (Chat / Feed / Goals / Ideas / Tasks / Mail /
Files), message list, input box, keyboard shortcuts. It is a skin on the
engine that already works (`login.py` + `gateway.py`, live-verified in
v0.4.0). The app adds no new protocol; it calls the same gateway methods
`evx send` uses.

The reference `muse-cli` TUI (MIT, Nik Ships) was studied for layout and
message shapes (`docs/TUI.md`, `bridge.py`). It is a TypeScript/OpenTUI
app with a separate Python bridge process. evx is different on purpose:
pure Python on Textual, Gateway in-process — no bridge process, no Bun,
no Node. Message shapes (roles, `seq`, option widgets, file references)
follow the reference's `bridge.py` because the server's shapes are the
same; the code is evx's own.

## Layout (matching the screenshot)

```
┌────────────────────────────────────────────────────────────────┐
│ ◆ muse   [Chat] [Feed] [Goals] [Ideas] [Tasks] [Mail] [Files]  │  top bar
│            main chat · online                                  │  status, right
├──────────┬─────────────────────────────────────────────────────┤
│ CHATS    │ Muse  11:22 AM                                     │
│ + new    │ Here's a first draft of the poster: ...             │
│          │                                                     │
│ ◆ Main   │ ┌ Book swap poster · image · 16 KB ──┐  (v1: text  │
│   chat   │ │ line, no download yet)             │   line only) │
│ ☆ Trip   │                                                     │
│   to Lis │ Muse  1:57 PM · update                              │
│ # Sourd… │ Heads up: the stone-fruit stall ...                 │
│   2      │                                                     │
│          │                        ┌ Can you plan my week? ─┐  │
│          │                        │                 2:02 PM │  │
│          │                                                     │
│          │ Muse  2:02 PM                                       │
│          │ Your week, at a glance ...                          │
│          │ [Yes] [Not now]            <- option widgets (v1)  │
├──────────┴─────────────────────────────────────────────────────┤
│ [Message your Muse ......................] [Attach] [Send]    │  input row
├────────────────────────────────────────────────────────────────┤
│ Tab browse chats · ^K go anywhere · / commands · ^N new chat  │  footer
│ F1 help                                                        │
└────────────────────────────────────────────────────────────────┘
```

- **Top bar:** the `muse` mark, the tab buttons, and on the right the
  active chat title + connection state (`online` / `connecting…` /
  `offline`).
- **Sidebar:** `CHATS` heading, `+ new` button, then every chat from
  `sessions.list` — the main chat first, then pinned, then by
  `updated_at_ms` desc, archived hidden. Main chat and side chats
  (threads, `is_thread`) are all listed; selecting one switches the
  active `session_id`. Each row shows the title, a relative age
  (`4m`, `2h`, `1d`), and an unread count when > 0. The main chat is
  always listed first: when `sessions.list` does not return it (it is
  implicit), the app synthesizes the row (`session_id` null). Read-only
  app channels (WhatsApp, Messenger, ...) are hidden: the server gives
  no channel marker in the session data the reference documents, so the
  filter matches the whole title against a list of app names
  (`is_channel_session`); a chat merely about an app stays. `evx
  sessions` prints the raw list, so a channel entry's real fields can
  be identified and the filter replaced with a proper marker.
- **Message list:** a scrollable list. Each message shows `Role  time`
  and the text. User messages are right-aligned in the screenshot; v1
  keeps them left-aligned with a `You` label (alignment is cosmetic,
  Textual alignment of wrapped text is fiddly — later polish).
- **Input row:** the message input, an `Attach` button and a `Send`
  button. Enter sends; `/` starts a command.
- **Footer:** the key hints, always visible.

## Widgets and screens

- `EvxApp(App)`: one screen. Containers: `#topbar`, `#sidebar`
  (`ListView` of chats), `#content` (chat view + stub view),
  `#input-row`, `#footer`.
- `HelpScreen(ModalScreen)`: F1. Lists every keybinding and command.
- `GoToScreen(ModalScreen)`: ^K. A list of all chats; pick one to jump
  to it. Esc closes.
- `NewChatScreen(ModalScreen)`: ^N. A title input + Create button.
  Empty title = untitled chat.
- `AttachScreen(ModalScreen)`: the Attach button or `/attach <path>`.
  A path input + Send button. Explains, in the modal itself, that the
  file's contents are sent as text (see Upload below).
- Messages are `Static` widgets built from `rich.text.Text` (bold role
  line, plain body — no markup parsing, so `*asterisks*` in a reply
  show literally). Option widgets render as a row of `Button`s under
  the message they belong to.

## Keybindings (matching the screenshot)

| Key | Action |
| --- | --- |
| `Tab` | move focus to the chat list (browse chats); Tab again returns to the input |
| `^K` | go anywhere: open the chat picker |
| `/` (typed in the input) | a command; Enter runs it |
| `^N` | new chat |
| `F1` | help |
| `Ctrl+C` / `Ctrl+Q` | quit (`Ctrl+Q` is the reliable one: a focused text input consumes `Ctrl+C` for copy) |

Two Textual quirks shape these keys, both found while testing:

- `Input` binds `^K` to delete-to-end-of-line, so the focused input
  would swallow the app's go-anywhere key. The app uses a
  `ChatInput(Input)` subclass that rebinds `^K` to the app's go-to
  action; every other input key stays as-is.
- The `Screen` binds `Tab` to `focus_next`, which wins over an
  app-level Tab binding. So the app overrides `action_focus_next`:
  in the main screen Tab means "browse chats", inside a modal it
  cycles as usual.

Commands (typed in the input, run on Enter):

| Command | Action |
| --- | --- |
| `/help` | show the help screen |
| `/new [title]` | start a new chat |
| `/chats` | focus the chat list |
| `/open <n>` | open the nth chat in the sidebar |
| `/main` | switch to the main chat |
| `/history` | reload the current chat's history |
| `/clear` | clear the message list (history is reloaded, not deleted) |
| `/attach <path>` | send a file's contents as text (see Upload) |
| `/login` | explains the app cannot log in by itself: run `evx login` in a terminal first |
| `/quit`, `/exit` | quit the app |

## How the app talks to the gateway

One rule governs everything: **exactly one consumer of the WebSocket.**
`Gateway` serializes `_read_frame` with a lock, but concurrent
`_exchange` calls drop each other's frames (a frame read for another
stream is skipped, not re-queued). So the app funnels every gateway
call through a single worker thread:

- `EvxApp` owns a `ThreadPoolExecutor(max_workers=1)`. Every gateway
  call is `await loop.run_in_executor(executor, fn)`.
- Sending uses `Gateway.send_only`: it opens `chat.stream` with
  `{items: [{type: "text", text}], node_id, capabilities: {}, **scope}`
  and returns at once — no baseline read, no wait loop. The reply
  arrives in `chat.history` and the 8-second poll delivers it (echo
  consumed, thinking cleared on the first assistant message). This is
  deliberate: the old path ran `send_message` here, which waits for the
  reply (WAIT 300 s, POLL 1 s, QUIET 10 s) inside the single worker
  thread, with the input disabled — the app froze on every send until
  the reply arrived. `evx send` (the CLI) still uses `send_message`,
  where a blocking wait is fine.
- Startup: `cmd_app` runs `login_from_file()` *before* launching the
  TUI (blocking, like `cmd_send`). No saved session → a clean error
  (`run evx login first`), exit 2, no TUI launched. The app receives a
  `LoginSession`; `on_mount` connects the `Gateway` in the executor
  (status `connecting…`), then loads `sessions.list` and the main
  chat's history.
- While idle, the app polls the active chat's history every 8 s
  (reference bridge behaviour) so proactive messages appear. The poll
  is skipped while a poll is already queued; a send no longer blocks
  it (send-only returns at once). If "thinking" has been on for over
  120 s with no reply, the poll clears it and says so — the reply may
  still arrive.

## Message model (from `chat.history` events)

`events_to_messages(events)` is a pure function (unit-tested):

- Only `message.user` / `message.assistant` events with text become
  messages. Text is `payload.display_text` (fallback `payload.content`).
- The `[[hatch_widget:…]]` / `[hatch_widget:…]` placeholder is stripped
  from the text (same regex as the reference).
- **Option widgets (quick replies):** `payload.widgets` entries with
  `kind == "option"` give `{"id", "options": [...], "selected": ...}`.
  `selected` is `state.data.selectedText`. Picking an option sends it
  as a normal message (the reference's rule) and marks the row picked.
- Files attached to a message (`payload.metadata.attachments`, or
  `payload.data` resources) render as a text line
  `Attached file: <label> (<path>)`. v1 does not download them.
- Role comes from `payload.role` (fallback `event_name`); `seq` orders
  messages; time is `occurred_at_ms` (fallback
  `display_text_updated_at_ms`, fallback now).

## Chats: all of them, including threads

`load_sessions(gw)` calls `call_json("sessions.list")` (GET
`/api/session/list`, confirmed in the 402-route table) and returns rows
`{session_id, title, is_thread, pinned, archived, updated_at_ms,
unread}`. Ordering: main chat (`session_id` null) first, then pinned,
then `updated_at_ms` desc; archived hidden. Read-only app channels
are hidden by title (`is_channel_session`); the main chat is
synthesized when the server does not list it (`ensure_main_chat`).
Switching a chat sets the active `session_id` and reloads history
(`chat_history(40, session_id)`).

New chat (`start_session(gw, title)`, confirmed routes): `session.start`
with body `{"method": "/api/session/start", "params": {"origin":
"fresh", "lifecycle": "persistent"}}`, then `session.rename` when a
title was given (the server ignores a title on start). The new chat
becomes active. Opening a chat carries a generation counter: if the
user picks another chat while a history load is still in flight, the
stale load is dropped instead of overwriting the new chat's messages.

## Send flow

Send-only, proven pattern from `evx send` in v0.4.0: open `chat.stream`
with `{items: [{type: "text", text}], node_id, capabilities: {},
**scope}` and return at once (`Gateway.send_only`); the reply arrives
in `chat.history` and the 8-second poll delivers it. A `Muse is
thinking…` line shows until the first assistant message; if it has been
on for over 120 s with no reply, the poll clears it and says so. The
input is never disabled while waiting. Genuine replies are
`message.assistant` events with a status, non-empty text, `seq` newer
than the last seen, and an empty `reply_to_message_id` (background
pushes are filtered the same way). The CLI's `send_message` still does
the blocking wait (WAIT 300 s, POLL 1 s, QUIET 10 s) with `on_reply` —
fine there, but it froze this app, so the app does not use it.

## Upload (file attach) — what is and is not possible yet

**Finding: there is no upload route.** The 402-method route table has
no `upload`, `media.upload`, `file.upload` or `chat.attach` method —
only downloads (`email.attachment.get`, `feed.unit.media`,
`idea-cards.media`, `git.show_file`, `media.raw`). The reference's
`PROTOCOL.md` documents the receiving side only: a user upload arrives
as `[image:<mime> workspace/<p>]` text with
`payload.metadata.attachments[]`. The web app's upload itself is not
in the gateway table, so it is almost certainly a separate HTTPS
upload (multipart POST to muse.ai, authenticated with the browser
session) followed by attach-by-reference in the chat message — but
that endpoint is **not established from the reference**, and evx does
not guess it.

**v1 therefore sends file contents as text.** The Attach button and
`/attach <path>` read the file and send its contents as the message —
exactly what `evx send --file` already does (proven live in v0.4.0).
The modal and the help text say so plainly: "Sent as text — real file
attachments are not supported yet." Files over 1 MB are refused with a
message (chat messages have size limits; a 1 MB text message would
likely fail or truncate). The upload path uses only the user's own
session from `evx login` (cookies → hatch token, same as every other
call). Nothing is hardcoded, no shared credential, no test fixture
with real user data; tests use fake paths and contents only.

**Next research step (not v1):** re-derive the real upload from the
live web bundle — find the multipart upload endpoint the web app
calls, what auth it takes, and how the returned reference is attached
to a `chat.stream` message — then implement true attachments. Until
then the contents-as-text path stays, clearly labelled.

## Tabs other than Chat (v1: stubs, no fake data)

Feed, Goals, Ideas, Tasks, Mail and Files appear in the tab bar like
the screenshot, but each shows an honest stub: "Feed is not in evx
yet — next module." Nothing is fetched and nothing is invented. The
reference bridge has methods for them (`feed`, `goals`, `ideas`,
`tasks`, `email`, `files`), so the routes exist behind the gateway;
mapping each to its gateway method and building its view is the next
module, one tab at a time. Do not guess a route for them.

## v1 scope vs later

- **v1 (0.5.0):** Chat fully working (all chats incl. threads, history,
  send + live replies, option widgets, /commands, ^N, ^K, F1, attach
  as text, idle polling). Other tabs as honest stubs.
- **Later:** Markdown rendering of replies; multiline input (TextArea,
  Shift+Enter newline); Feed/Goals/Ideas/Tasks/Mail/Files tabs, one at
  a time; true file attachments (after the upload research above);
  session ops (rename/pin/archive/delete); downloading presented files;
  demo mode with a fake gateway.

## Tests

- `tests/test_app.py`: Textual pilot tests with a fake gateway
  (injected into the app constructor): open chat, send, reply appears,
  switch chats, option button sends its text, stub tab shows the
  not-yet message. No network, no real session.
- `tests/test_app_parse.py`: unit tests for the pure functions —
  `events_to_messages` (roles, placeholder stripping, choices,
  files), session ordering, command parsing, relative time.
- Full suite: `.venv/bin/python -m unittest discover -s tests`.

## Running it

Windows (Windows Terminal, not the legacy console — Textual needs a
modern terminal):

```powershell
.venv-win\Scripts\Activate.ps1
pip install -e .
evx login        # once, if no saved session yet
evx app
```

Linux/macOS: same from the repo venv (`.venv/bin/evx app`). The live
test runs on J_F's Windows machine; the VM cannot reach muse.ai.
