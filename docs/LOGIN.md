# Login — how our client authenticates

Our client talks to muse.ai the same way the web app does: with the
browser session (cookies), not with a username and password. There is
no password to type in the terminal, and cookies are never printed or
written to logs.

Derived from the protocol documented by `muse-cli` (MIT, Nik Ships),
checked against its `docs/PROTOCOL.md` and `src/muse_cli/gateway.py`.
The gateway API is unversioned and can change without notice; if calls
start failing, re-derive it from a fresh web bundle.

## The one-command login

`evx login` automates the whole process, so the manual steps below
are the fallback, not the norm:

1. **Try every source, newest first:** Firefox, every Chromium
   browser, the running browser over CDP, then the exported
   `cookies-<browser>.txt` files in `~/.config/evx/`.
2. **If nothing works, fix it:** evx opens a muse.ai tab itself —
   through the browser WebSocket (`Target.createTarget`, so it works
   even when `/json/*` 404s), or in the default browser — waits for
   the page to load, and tries again. `--no-open` skips this step.
3. **Save the working session** to `~/.config/evx/cookies.txt` and
   verify it end to end (auth/check → session → hatch token).

`evx doctor` diagnoses the same pipeline without logging in: which
browsers have a session, whether CDP answers, whether a muse.ai tab
is open, which cookies files exist, whether the saved session is
still valid — each check with the exact command that fixes it.

What still needs you, once: **sign in to muse.ai in the browser**,
and **enable remote debugging once** in `edge://inspect` (it stays
on across restarts). evx cannot sign in for you, and it cannot flip
that toggle itself. After that, `evx login` is one command, and
`evx keepalive` (every 3 days) plus `evx refresh` keep the session
alive without you.

## The flow, in 4 steps

```
1. Browser cookies
     └─> the key cookie is `hatch_sess` (domain muse.ai / .muse.ai)
2. POST https://muse.ai/api/auth/check        (cookies, empty body)
     └─> { "access_token": "..." }
3. GET  https://muse.ai/api/session            (cookies)
     └─> { "vm_id": "...", ... }   ← your assigned personal VM
4. POST https://muse.ai/api/hatch/token       (cookies + Bearer access_token)
     body: { "vmAddress": "wss://<vm_id>.metaaivm.com/", "vmName": "<vm_id>" }
     └─> { "token": "..." }        ← token for the WebSocket tunnel
```

After this comes the transport (outside the login's scope): a
WebSocket to `wss://hatch.metaaivm.com/v1/noise?vm_id=..&auth_token=..`
with a Noise_XX_25519_AESGCM_SHA256 handshake and protobuf envelopes.
That is the gateway module (`src/evx/gateway.py`), documented in
`docs/GATEWAY.md` and designed in `docs/GATEWAY-DESIGN.md`.

## Details that matter

- **The cookies are the login.** They are saved to
  `~/.config/evx/cookies.txt` with mode `0600` (only your user can
  read it). They are never printed, not in `--help`, not in errors,
  not in log files.
- **The browser can be closed.** Exporting reads the cookie file from
  disk; it does not need the browser running.
- **Firefox (Linux):** `cookies.sqlite` stores plain values. The
  profile with the newest unexpired `hatch_sess` is read. The database
  is copied to a temp dir first because the browser locks the
  original. Only rows for `muse.ai` / `.muse.ai` with
  `originAttributes = ''` (the default container) are read. `expiry`
  is milliseconds in current Firefox, seconds in older releases; `0`
  is a session cookie.
- **Chromium on Linux/macOS:** values are AES-128-CBC with a key
  derived by PBKDF2-HMAC-SHA1 from the OS keychain (Linux: Secret
  Service, 1 iteration; macOS: Keychain, 1003 iterations), salt
  `saltysalt`, IV = 16 spaces. On Linux, when no keyring is
  configured, Chromium falls back to the password `peanuts` and evx
  tries that too. Chromium 130+ prefixes the value with SHA-256 of
  the host; evx strips it. Decryption uses `cryptography` when
  installed, else the `openssl` CLI.
- **Chromium on Windows:** cookies use app-bound encryption that only
  the browser itself can undo, so evx asks the running browser over
  CDP (`--remote-debugging-port=9222`): `Network.getAllCookies`. Under
  WSL the browser runs on the Windows host: evx tries `127.0.0.1`
  first, then the Windows host IP from `/etc/resolv.conf`
  (localhost forwarding is not always on). `--cdp-host` forces one
  host. The WebSocket URL the browser reports is rewritten to the
  host and port that answered. When no endpoint answers, the error
  names every host tried and why it failed, so a refused connection
  is not confused with a server that accepts TCP but returns
  nothing. The probe tries /json/version first and then /json/list:
  some Edge builds answer 404 with an empty body on /json/version
  while still serving the targets list. When every /json/* endpoint
  answers 404, evx connects directly to the browser WebSocket from
  the DevToolsActivePort file (second line,
  `/devtools/browser/<guid>`), lists the targets with
  `Target.getTargets`, attaches to the muse.ai page and reads its
  cookies there — the same endpoint Puppeteer and the DevTools MCP
  server use. CDP messages are sent as TEXT frames: curl_cffi
  defaults to BINARY, which Edge's DevTools server rejects by closing
  the connection (the first call then fails with "Server EOF"). When the WebSocket path also fails, the error says why
  for every host tried. When the requested port does not
  answer, evx also reads the `DevToolsActivePort` file in every
  Chromium user-data dir (first line = the port) and tries that port
  — that is how a session enabled from `edge://inspect` (Remote
  debugging → "Allow remote debugging for this browser instance",
  which works with the default profile and no command-line flag) is
  found. On Windows the profiles live one level deeper, under
  "User Data" (`%LOCALAPPDATA%\Microsoft\Edge\User Data\Default`),
  and evx searches both layouts. Microsoft's own doc for the flag approach requires a
  non-default `--user-data-dir` (`msedge.exe
  --remote-debugging-port=9222 --user-data-dir="C:\temp\edge-debug"`),
  which is why the bare flag on the default profile may open no port
  at all.
- **Safari:** not supported (its cookie store is a different binary
  format). Use any Chromium browser, Firefox, or `cookies.txt`.
- **Manual export:** hand-export the cookies to `cookies.txt`
  (`a=b; c=d` format, or `{"cookies": {...}}` JSON, or a Netscape jar).
  That is what `evx login --cookie-file` does.
- **`evx export-cookies`:** the same file without the extension.
  Reads the session from the browser (`--browser auto` by default,
  or one of firefox, chrome, brave, edge, chromium, arc, cdp) and
  writes it as a Netscape `cookies.txt` (muse.ai rows only) to
  `--output` (default `./cookies.txt`). Then `evx login --cookie-file`
  can use it. On Windows the Edge read still goes through CDP.
- **`evx export-cookies --browser all`:** one file per browser
  (`cookies-<browser>.txt`) in `~/.config/evx/`, skipping the ones
  that fail and saying which file to export by hand instead. Then
  `evx login --browser cookies` tries those files, newest session
  first, until one works; `evx login --browser auto` and `evx refresh`
  fall back to the files the same way when no browser answers.
  On Windows the files live in `%USERPROFILE%\.config\evx\`
  (`C:\Users\<you>\.config\evx\`, reachable from WSL as
  `/mnt/c/Users/<you>/.config/evx/`).
- **POSTs to muse.ai need browser headers** (`Sec-Fetch-*`, `Origin`,
  `Referer`) or they return 403. That is why requests use `curl_cffi`
  with `impersonate="chrome"`: a real Chrome TLS fingerprint. With
  stdlib `urllib` the edge may reject the connection.
- **Expired session:** `auth/check` returning non-200 means expired
  cookies → export them again. Never retry in a loop with the same
  cookies.
- **VM unavailable:** `/api/session` may return 200 with
  `{"status": "unavailable", "vm_resolution_issue": {"kind": "retryable"}}`
  while the VM restarts. That is NOT a login error: retry later or
  wake a known VM by id.
- **Never overwrite a working cookies.txt** with a fresh export that
  has no valid, unexpired `hatch_sess`.

## Background renewal

**How long does the cookie last?** There is no published fixed
number: the cookie carries its own expiry date, set by the server, and
the client reads it from Firefox (`hatch_sess_expires`). Derived
tokens (`access_token`, hatch token) last ~15 min and are re-fetched
on every use. The browser session refreshes with normal use: when the
user opens muse.ai, the server extends the session there.

**Can the script renew it on its own?** It cannot mint a new cookie:
only the server issues one. What `evx` does in the background:

1. `evx refresh` — re-reads the machine's browsers (where the server
   already refreshed the session through normal use), validates
   against `auth/check`, captures a `Set-Cookie` with a fresh
   `hatch_sess` if the server rotated the session in that response,
   and saves only if the new session is valid. Never overwrites a
   working session with an empty or expired one.
2. `evx daemon [--interval 30]` — the same thing in a loop every 30
   min, warning when under 24 h remain (then the user must sign in
   again in the browser).
3. `evx install-systemd` — writes the systemd timer
   (`evx-refresh.timer`, every 30 min) without enabling it; enable it
   with `systemctl --user enable --now evx-refresh.timer`.
4. `evx status` — shows `days_left` from the expiry stored in
   `~/.config/evx/session.json` (metadata only, never values).

## Keepalive — open the page so the server extends the session

`refresh` only re-reads what the browser already has. If the user
never opens muse.ai, the session still expires. `evx keepalive`
fixes that: it opens `https://muse.ai` once, lets it load, closes it,
then runs `refresh`.

- **CDP first:** if a Chromium browser runs with
  `--remote-debugging-port=9222`, evx opens a tab, waits 20 s, closes
  it. The user sees a tab flash briefly.
- **Headless fallback:** if no browser is running, evx launches
  headless Chrome with the real profile to load the page once.
  Nothing is shown at all. (Only when the browser is NOT running: a
  second instance cannot share a locked profile.)
- **Toast first:** a notification is shown before anything opens
  (`notify-send` on Linux) so the user is never surprised by a tab
  opening on its own. Nothing is ever done silently in a visible
  window. `--no-notify` skips it.
- **Schedule:** `evx install-keepalive` writes the systemd timer
  (`evx-keepalive.timer`, every 3 days); enable with
  `systemctl --user enable --now evx-keepalive.timer`. Without
  systemd (WSL, Alpine), `evx install-cron` prints the crontab line
  for every 3 days at 09:00 — add it with `crontab -e`.

## Browsers

`evx login` and `evx refresh` take `--browser` (default: `auto`,
whichever browser has the newest unexpired login):

| Browser | Linux | macOS | Windows |
|---|---|---|---|
| Firefox | direct read | direct read | direct read (incl. WSL `/mnt/c`) |
| Chrome | direct read | direct read | CDP (`--remote-debugging-port=9222`) |
| Brave, Edge, Chromium, Arc | direct read | direct read | CDP |
| Safari | — | not supported | — |

`--browser cdp` reads from the running browser over CDP on any OS.
`--cookie-file` bypasses browsers entirely.

## Files

- `src/evx/cookies.py` — Firefox reading and `cookies.txt` parsing.
- `src/evx/browsers.py` — Chromium reading (Linux/macOS) and CDP.
- `src/evx/keepalive.py` — open the page once (CDP / headless), toast.
- `src/evx/login.py` — the 3 HTTPS calls and the `login()` flow.
- `tests/test_login.py` — tests with mocked HTTP, never touching muse.ai.
- `tests/test_browsers.py` — Chromium decrypt (real AES round-trip) + CDP.
- `tests/test_keepalive.py` — keepalive with the browser mocked.
