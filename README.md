# evx — a terminal client for muse.ai

A terminal client built by J_F and Muse to talk to your personal
muse.ai agent without opening the browser. It starts with login; chat
comes next.

## Help

```bash
evx --help            # all commands
evx login --help      # login options
evx daemon --help     # background renewal options
```

## How login works

No username, no password. The client uses your browser session:

1. Reads the muse.ai cookies (`hatch_sess`) from Firefox, or from a
   `cookies.txt` you hand it.
2. `POST /api/auth/check` → `access_token`
3. `GET /api/session` → your personal VM (`vm_id`)
4. `POST /api/hatch/token` → token for the tunnel to the VM

The browser can be closed: exporting reads the cookie file from disk.
Full detail in `docs/LOGIN.md`.

## Install (on Linux)

```bash
git clone https://github.com/S-daemon/evx.git
cd evx
python3 -m venv .venv
.venv/bin/pip install -e .
```

## Usage

```bash
# 1. Sign in to muse.ai in Firefox (once, in the normal browser)
# 2. Export the session and verify the login:
evx login --firefox

# Check whether the session is still alive:
evx status
```

If you don't use Firefox, hand-export the cookies to a file
(`a=b; c=d`, JSON, or Netscape jar) and run:

```bash
evx login --cookie-file ~/cookies.txt
```

The session is stored in `~/.config/evx/cookies.txt` with mode `0600`.
Cookies and tokens are never printed.

## Background renewal

Only the server can issue a cookie, so the script cannot mint a new
one. What it does is re-read your Firefox every 30 minutes: when you
use muse.ai in the browser, the server refreshes the session there and
the client picks it up on its own.

```bash
evx refresh            # renew once
evx daemon             # loop every 30 min (Ctrl-C to stop)
evx install-systemd    # write the timer (without enabling it)
systemctl --user enable --now evx-refresh.timer   # enable it
evx status             # see days left on the session
```

With under 24 h left, it warns you to sign in to muse.ai in the
browser again before the session dies.

## Status

- [x] Login (cookies → access_token → VM → hatch token)
- [x] Firefox reading on Linux
- [x] Background renewal (`refresh`, `daemon`, systemd timer)
- [x] 17 unit tests with mocked HTTP (`python -m unittest discover -s tests`)
- [ ] Noise tunnel + protobuf (`gateway.py`) — next module
- [ ] `send` / chat

## Security

Cookies are your login. Never paste them in chat, never upload them
anywhere, never share them. This project is only for your own account,
on your own machine.

## Credits

Login protocol derived from [muse-cli](https://github.com/nikships/muse-cli)
(MIT, Nik Ships). `evx` itself is MIT licensed, see `LICENSE`.
