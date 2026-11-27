"""Login to muse.ai: cookies -> access_token -> VM -> hatch token.

Flow (see docs/LOGIN.md):
  1. POST /api/auth/check   with the cookies            -> access_token
  2. GET  /api/session      with the cookies            -> vm_id
  3. POST /api/hatch/token  with cookies + Bearer token -> hatch token

Tokens are secrets just like cookies: they live in memory and are never
printed. Requests use curl_cffi with a Chrome fingerprint because
muse.ai requires Sec-Fetch-* headers and rejects odd TLS fingerprints.
"""
import json
import os

from curl_cffi import requests as rq

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36")

DEFAULT_COOKIE_FILE = os.path.expanduser("~/.config/evx/cookies.txt")


class AuthError(RuntimeError):
    pass


class VMUnavailable(RuntimeError):
    pass


def _headers(cookies, access_token=None):
    h = {
        "User-Agent": UA,
        "Referer": "https://muse.ai/",
        "Origin": "https://muse.ai",
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Cookie": cookies,
    }
    if access_token:
        h["Authorization"] = f"Bearer {access_token}"
    return h


def auth_check_with_headers(cookies):
    """POST /api/auth/check -> (access_token, [Set-Cookie, ...]).

    The second value matters for renewal: if the server rotates the
    session in this response, the new cookie arrives there.
    """
    r = rq.post("https://muse.ai/api/auth/check", headers=_headers(cookies),
                data=b"", impersonate="chrome", timeout=20)
    if r.status_code != 200:
        raise AuthError(f"auth/check -> {r.status_code} "
                        "(cookies expired? export them again)")
    try:
        token = r.json()["access_token"]
    except (ValueError, KeyError):
        raise AuthError("auth/check returned something unexpected")
    set_cookie = r.headers.get("set-cookie")
    if isinstance(set_cookie, str):
        set_cookie = [set_cookie]
    return token, set_cookie or []


def fetch_access_token(cookies):
    """POST /api/auth/check -> access_token. Non-200 means expired cookies."""
    token, _ = auth_check_with_headers(cookies)
    return token


def fetch_session_info(cookies):
    """GET /api/session -> info about the assigned personal VM."""
    r = rq.get("https://muse.ai/api/session", headers=_headers(cookies),
               impersonate="chrome", timeout=20)
    if r.status_code != 200:
        raise AuthError(f"api/session -> {r.status_code} "
                        "(cookies expired? export them again)")
    try:
        info = r.json()
    except ValueError:
        raise AuthError("api/session returned non-JSON")
    if "vm_id" not in info:
        # The VM is restarting: not a login error, just wait.
        raise VMUnavailable(f"VM unavailable ({info!r}); retry shortly")
    return info


def fetch_hatch_token(cookies, access_token, vm_id):
    """POST /api/hatch/token -> token for the WebSocket tunnel to the VM."""
    r = rq.post(
        "https://muse.ai/api/hatch/token",
        headers=_headers(cookies, access_token),
        json={"vmAddress": f"wss://{vm_id}.metaaivm.com/", "vmName": vm_id},
        impersonate="chrome", timeout=20,
    )
    if r.status_code != 200:
        raise AuthError(f"hatch/token -> {r.status_code}")
    try:
        return r.json()["token"]
    except (ValueError, KeyError):
        raise AuthError("hatch/token returned something unexpected")


class LoginSession:
    """A session ready to open the tunnel to the VM. No secrets in repr."""

    def __init__(self, vm_id, access_token, hatch_token):
        self.vm_id = vm_id
        self.access_token = access_token
        self.hatch_token = hatch_token

    @property
    def ws_url(self):
        import urllib.parse
        return ("wss://hatch.metaaivm.com/v1/noise"
                f"?vm_id={self.vm_id}"
                f"&auth_token={urllib.parse.quote(self.hatch_token, safe='')}")

    def __repr__(self):
        return f"LoginSession(vm_id={self.vm_id!r}, tokens=<hidden>)"


def login(cookies, vm_id=None):
    """The full flow. `cookies` is the `a=b; c=d` header."""
    if not cookies or "hatch_sess=" not in cookies:
        raise AuthError("missing cookies (no hatch_sess, no login)")
    access_token = fetch_access_token(cookies)
    if vm_id is None:
        vm_id = fetch_session_info(cookies)["vm_id"]
    hatch_token = fetch_hatch_token(cookies, access_token, vm_id)
    return LoginSession(vm_id, access_token, hatch_token)


def login_from_file(path=DEFAULT_COOKIE_FILE, vm_id=None):
    """Log in reading cookies.txt. For `evx login`."""
    from .cookies import load_cookies
    return login(load_cookies(path), vm_id=vm_id)


def login_from_cookie_files(vm_id=None):
    """Log in from the exported cookies files, newest first.

    Returns (session, header, origin). Raises AuthError when no file
    holds a working session; VMUnavailable propagates (the VM being
    down is not a cookie problem).
    """
    from .cookies import find_cookie_files, load_cookies, CookieError
    files = find_cookie_files()
    if not files:
        raise AuthError("no exported cookies files found "
                        "(run `evx export-cookies --browser all` first)")
    errors = []
    for path, _expiry in files:
        try:
            header = load_cookies(path)
        except (CookieError, OSError) as e:
            errors.append(f"{path}: {e}")
            continue
        try:
            return login(header, vm_id=vm_id), header, f"file {path}"
        except AuthError as e:
            errors.append(f"{path}: {e}")
    raise AuthError("no working session in the exported cookies files "
                    "(" + "; ".join(errors) + ")")


def login_from_firefox(vm_id=None):
    """Log in reading this machine's Firefox directly."""
    from .cookies import read_firefox_cookies, jar_to_header
    jar, _source = read_firefox_cookies()
    return login(jar_to_header(jar), vm_id=vm_id)


def status(cookies):
    """Lightweight check: just says whether the cookies are still alive and which VM they map to."""
    access_token = fetch_access_token(cookies)
    info = fetch_session_info(cookies)
    return {"ok": True, "vm_id": info.get("vm_id"),
            "access_token_obtained": bool(access_token)}


# -- background renewal ----------------------------------------------------
#
# The hatch_sess cookie is only issued by the server: no script can mint
# a new one. What CAN be done in the background is:
#   1. Re-read the machine's Firefox: when the user browses muse.ai,
#      the server refreshes the session there, and the client picks it
#      up on its own, with nothing to do.
#   2. Capture a Set-Cookie carrying a fresh hatch_sess if the server
#      rotates the session while answering auth/check.
#   3. Warn in advance when expiry approaches (< 24 h), so the user
#      signs in again in the browser before it dies.
# Derived tokens (access_token, hatch token) last ~15 min and are already
# re-fetched on every use; that is not the cookie.

DEFAULT_META_FILE = os.path.expanduser("~/.config/evx/session.json")
WARN_SECONDS = 24 * 3600


def _read_source(source, browser=None, cookie_file=DEFAULT_COOKIE_FILE,
                 cdp_host=None):
    """(header, expiry, origin) from the requested source.

    source: "auto" (whichever browser has the newest login), "firefox",
    "chromium", "cdp" (running browser over remote debugging), "file".
    """
    from .cookies import (load_cookies, read_firefox_cookies, jar_to_header,
                          hatch_sess_expiry)
    if source == "file":
        return load_cookies(cookie_file), None, f"file {cookie_file}"
    if source == "firefox":
        jar, origin = read_firefox_cookies()
    elif source == "chromium":
        from .browsers import read_chromium_cookies
        jar, origin = read_chromium_cookies(browser or "auto")
    elif source == "cdp":
        from .browsers import cdp_get_cookies
        jar, origin = cdp_get_cookies(host=cdp_host)
    else:  # "auto"
        from .browsers import read_any_browser
        jar, origin = read_any_browser(cdp_host=cdp_host)
    return jar_to_header(jar), hatch_sess_expiry(jar), origin


def _read_candidates(source, browser=None, cookie_file=DEFAULT_COOKIE_FILE,
                     cdp_host=None):
    """[(header, expiry, origin)] to try, newest first.

    source "auto": the browser with the newest login, then the
    exported cookies files. source "cookies": only the files.
    """
    from .cookies import find_cookie_files, load_cookies, CookieError
    candidates = []
    if source == "auto":
        try:
            candidates.append(_read_source("auto", browser, cookie_file, cdp_host))
        except (CookieError, OSError):
            pass  # no browser session; the files below are the fallback
    for path, expiry in find_cookie_files():
        try:
            header = load_cookies(path)
        except (CookieError, OSError):
            continue
        candidates.append((header, expiry, f"file {path}"))
    return candidates


def refresh_session(source="auto", browser=None, cookie_file=DEFAULT_COOKIE_FILE,
                    meta_file=DEFAULT_META_FILE, vm_id=None, cdp_host=None):
    """Renew the saved session. Returns a report (no secrets).

    Reads the source (Firefox or the file), validates against auth/check,
    captures a rotated cookie if the server sends one, and saves only if
    the new session is valid and unexpired. Never overwrites a working
    session with an empty or expired one.

    source "auto" tries the browser first, then the exported cookies
    files (newest first); source "cookies" tries only the files.
    """
    if source in ("auto", "cookies"):
        candidates = _read_candidates(source, browser, cookie_file, cdp_host)
    else:
        candidates = [_read_source(source, browser, cookie_file, cdp_host)]
    errors = []
    for header, expiry, origin in candidates:
        if "hatch_sess=" not in header:
            errors.append(f"{origin}: no hatch_sess")
            continue
        try:
            return _refresh_one(header, expiry, origin, cookie_file,
                                meta_file, vm_id)
        except AuthError as e:
            errors.append(f"{origin}: {e}")
    raise AuthError("no working session"
                    + (": " + "; ".join(errors) if errors else ""))


def _refresh_one(header, expiry, origin, cookie_file, meta_file, vm_id):
    """Validate one source against auth/check and save it if it works."""
    from .cookies import (load_cookies, set_cookie_expiry,
                          save_cookies, save_session_meta)
    import time as _time

    access_token, set_cookies = auth_check_with_headers(header)
    # If the server rotated the session, the new one is in Set-Cookie.
    for sc in set_cookies:
        if "hatch_sess=" in sc:
            new_val = sc.split("hatch_sess=", 1)[1].split(";")[0].strip()
            if new_val:
                parts = [p for p in header.split("; ") if not p.startswith("hatch_sess=")]
                header = "; ".join(parts + [f"hatch_sess={new_val}"])
                exp = set_cookie_expiry(sc)
                if exp:
                    expiry = exp
    info = fetch_session_info(header)
    new_vm_id = info.get("vm_id") or vm_id

    updated = False
    try:
        old = load_cookies(cookie_file)
    except (OSError, Exception):
        old = ""
    if header != old:
        save_cookies(header, cookie_file)
        updated = True
    now = int(_time.time())
    days_left = round((expiry - now) / 86400, 1) if expiry else None
    save_session_meta({"vm_id": new_vm_id, "source": origin,
                       "hatch_sess_expires": expiry, "saved_at": now,
                       "access_token_obtained": bool(access_token)}, meta_file)
    return {"ok": True, "source": origin, "updated": updated,
            "vm_id": new_vm_id, "hatch_sess_expires": expiry,
            "days_left": days_left,
            "warning": (days_left is not None and days_left < 1),
            "warning_text": ("the session expires in under 24 h: "
                             "sign in to muse.ai in the browser again")
                            if days_left is not None and days_left < 1 else None}


def run_daemon(interval_seconds=1800, stop_after=None, sleep=None,
               refresh_fn=None, log=None):
    """Renewal loop: refresh every `interval_seconds`, forever.

    `stop_after` (tests only) stops after N rounds. `sleep` and
    `refresh_fn` can be injected in tests.
    """
    import time as _time
    if sleep is None:
        sleep = _time.sleep
    if refresh_fn is None:
        refresh_fn = refresh_session
    if log is None:
        import sys as _sys
        log = lambda msg: print(msg, file=_sys.stderr)
    rounds = 0
    while True:
        try:
            rep = refresh_fn()
            stamp = _time.strftime("%Y-%m-%d %H:%M:%S")
            msg = (f"[{stamp}] refresh ok (source: {rep.get('source')}, "
                   f"updated: {rep.get('updated')}, "
                   f"days left: {rep.get('days_left')})")
            if rep.get("warning"):
                msg += " WARNING: " + (rep.get("warning_text") or "")
            log(msg)
        except Exception as e:  # noqa: BLE001 - the daemon must not die
            log(f"[{_time.strftime('%Y-%m-%d %H:%M:%S')}] refresh failed: {e}")
        rounds += 1
        if stop_after is not None and rounds >= stop_after:
            return rounds
        sleep(interval_seconds)
