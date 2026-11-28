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

1. Reads the muse.ai cookies (`hatch_sess`) from any common browser
   — Firefox, Chrome, Brave, Edge, Chromium, Arc — or from a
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
# 1. Sign in to muse.ai in your browser (once, in the normal browser)
# 2. The one-command login: tries every source, opens a muse.ai tab
#    itself if none works, and verifies the login end to end.
evx login

# Diagnose the pipeline when it fails:
evx doctor

# Pick a browser explicitly:
evx login --browser chrome
evx login --browser firefox

# Check whether the session is still alive:
evx status
```

If no browser can be read directly (e.g. Chromium on Windows without
remote debugging), export the cookies once per browser and let the
login find them:

```bash
evx login --cookie-file ~/cookies.txt
```

On Windows, start the browser with `--remote-debugging-port=9222` so
evx can ask the browser itself for its cookies (`evx login --browser cdp`).
Microsoft's doc requires a non-default `--user-data-dir` with the flag;
alternatively enable remote debugging in `edge://inspect` (Remote
debugging → "Allow remote debugging for this browser instance") and evx
finds the port from the `DevToolsActivePort` file. Under WSL, evx tries
`127.0.0.1` first and then the Windows host IP from `/etc/resolv.conf`;
`--cdp-host <ip>` forces one host.

The session is stored in `~/.config/evx/cookies.txt` with mode `0600`.
Cookies and tokens are never printed.

## Background renewal

Only the server can issue a cookie, so the script cannot mint a new
one. What it does is re-read your browsers every 30 minutes: when you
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

## Keepalive — open the page every 3 days

`refresh` only re-reads what the browser already has. If you never
open muse.ai, the session still expires. `evx keepalive` opens the
page once (a tab in the running browser, or a headless load when the
browser is closed), lets it load, closes it, then runs `refresh`.
A toast notification is shown first, so nothing opens by surprise.

```bash
evx keepalive                    # open once, renew
evx install-keepalive            # write the 3-day timer (systemd)
systemctl --user enable --now evx-keepalive.timer
evx install-cron                 # print the crontab line (WSL / no systemd)
```

## Status

- [x] Login (cookies → access_token → VM → hatch token)
- [x] Multi-browser reading (Firefox, Chrome, Brave, Edge, Chromium, Arc; CDP on Windows)
- [x] Background renewal (`refresh`, `daemon`, systemd timer)
- [x] Keepalive (`keepalive`, 3-day timer / cron, toast notification)
- [x] 59 unit tests with mocked HTTP and mocked browser (`python -m unittest discover -s tests`)
- [ ] Noise tunnel + protobuf (`gateway.py`) — next module
- [ ] `send` / chat

## Security

Cookies are your login. Never paste them in chat, never upload them
anywhere, never share them. This project is only for your own account,
on your own machine.

## Credits

Login protocol derived from [muse-cli](https://github.com/nikships/muse-cli)
(MIT, Nik Ships). `evx` itself is MIT licensed, see `LICENSE`.
