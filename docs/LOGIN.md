# Login — how our client authenticates

Our client talks to muse.ai the same way the web app does: with the
browser session (cookies), not with a username and password. There is
no password to type in the terminal, and cookies are never printed or
written to logs.

Derived from the protocol documented by `muse-cli` (MIT, Nik Ships),
checked against its `docs/PROTOCOL.md` and `src/muse_cli/gateway.py`.
The gateway API is unversioned and can change without notice; if calls
start failing, re-derive it from a fresh web bundle.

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
That is the next module (`gateway.py`), not this one.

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
- **Chromium on Linux:** it uses app-bound encryption that only the
  browser itself can undo, so it cannot be read directly as on macOS.
  Options: Firefox, or hand-export the cookies to `cookies.txt`
  (`a=b; c=d` format, or `{"cookies": {...}}` JSON, or a Netscape jar).
  That is what `evx login --cookie-file` does.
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

1. `evx refresh` — re-reads the machine's Firefox (where the server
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

## Files

- `src/evx/cookies.py` — Firefox reading and `cookies.txt` parsing.
- `src/evx/login.py` — the 3 HTTPS calls and the `login()` flow.
- `tests/test_login.py` — tests with mocked HTTP, never touching muse.ai.
