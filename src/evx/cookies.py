"""Read the muse.ai login from the browser or from a file.

The key cookie is `hatch_sess` (domain muse.ai / .muse.ai). Cookie
values are the user's login: they are never printed or written to logs.
Only muse.ai rows are read, nothing else.

Firefox (Linux): cookies.sqlite stores plain values, so there is nothing
to decrypt. Chromium on Linux uses app-bound encryption that only the
browser itself can undo: there you use a hand-exported cookies.txt.
"""
import glob
import json
import os
import shutil
import sqlite3
import tempfile
import time
from email.utils import parsedate_to_datetime

FIREFOX_SQL = ("SELECT host, name, path, isSecure, expiry, value FROM moz_cookies "
               "WHERE host IN ('muse.ai', '.muse.ai') AND originAttributes = ''")

# Where `evx export-cookies --browser all` writes one file per browser,
# and where `evx login --browser cookies` looks for them.
EVX_CONFIG_DIR = os.path.expanduser("~/.config/evx")
LEGACY_COOKIE_FILE = os.path.expanduser("~/cookies.txt")


class CookieError(RuntimeError):
    pass


def firefox_roots():
    """Directories that hold Firefox profile folders on this system."""
    home = os.path.expanduser("~")
    roots = [os.path.join(home, rel) for rel in (
        ".mozilla/firefox", "snap/firefox/common/.mozilla/firefox",
        ".var/app/org.mozilla.firefox/.mozilla/firefox")]
    # WSL: the Windows Firefox lives under /mnt/c.
    for user_dir in glob.glob("/mnt/c/Users/*"):
        roaming = os.path.join(user_dir, "AppData", "Roaming",
                               "Mozilla", "Firefox", "Profiles")
        if os.path.isdir(roaming):
            roots.append(roaming)
    return roots


def _firefox_expires(expiry):
    # Current Firefox stores milliseconds, older releases seconds; 0 is a session cookie.
    return int(expiry / 1000 if expiry > 1e11 else expiry or 0)


def _muse_rows(path):
    """muse.ai rows from a copy of the database (the browser locks the original)."""
    try:
        with tempfile.TemporaryDirectory(prefix="evx-cookies-") as tmp:  # mode 0700
            copy = os.path.join(tmp, "cookies.sqlite")
            shutil.copy(path, copy)
            for suffix in ("-wal", "-shm"):
                src = path + suffix
                if os.path.isfile(src):
                    shutil.copy(src, copy + suffix)
            db = sqlite3.connect(copy)
            try:
                return db.execute(FIREFOX_SQL).fetchall()
            finally:
                db.close()
    except (OSError, sqlite3.Error) as e:
        raise CookieError(f"could not read {path}: {e}")


def read_firefox_cookies():
    """(jar, source) from the Firefox profile with the newest muse.ai login.

    jar is a list of dicts {name, value, domain, path, secure, expires}.
    The profile with the newest unexpired `hatch_sess` wins.
    """
    paths = sorted(p for root in firefox_roots()
                   for p in glob.glob(os.path.join(glob.escape(root), "*", "cookies.sqlite")))
    if not paths:
        raise CookieError("no Firefox profile found")
    now = time.time()
    best, errors = None, []
    for path in paths:
        try:
            rows = _muse_rows(path)
        except CookieError as e:
            errors.append(str(e))
            continue
        jar = [{"name": name, "domain": host, "path": cpath or "/", "secure": bool(secure),
                "expires": _firefox_expires(expiry), "value": value or ""}
               for host, name, cpath, secure, expiry, value in rows]
        jar = [c for c in jar if not c["expires"] or c["expires"] > now]
        sess = [c["expires"] or float("inf") for c in jar if c["name"] == "hatch_sess" and c["value"]]
        if sess and (best is None or max(sess) > best[0]):
            best = (max(sess), jar, path)
    if best:
        return best[1], f"firefox ({os.path.basename(os.path.dirname(best[2]))})"
    if errors:
        raise CookieError("; ".join(errors))
    raise CookieError("no muse.ai login (hatch_sess) in Firefox")


def jar_to_header(jar):
    """Cookie list -> `Cookie: a=b; c=d` header."""
    return "; ".join(f"{c['name']}={c['value']}" for c in jar if c.get("value"))


def find_cookie(jar, name):
    """The cookie with that name in the jar, or None."""
    for c in jar:
        if c.get("name") == name:
            return c
    return None


def hatch_sess_expiry(jar):
    """Expiry (epoch seconds) of hatch_sess in the jar, or None.

    0 or missing = session cookie with no date: the server invalidates
    it whenever it wants, so there is no date to show.
    """
    c = find_cookie(jar, "hatch_sess")
    if not c:
        return None
    exp = c.get("expires") or 0
    return exp if exp > 0 else None


def set_cookie_expiry(header_value, name="hatch_sess"):
    """Expiry (epoch) of a cookie in a Set-Cookie header, or None."""
    if not header_value:
        return None
    for part in header_value.split(";"):
        part = part.strip()
        if part.lower().startswith("expires="):
            try:
                dt = parsedate_to_datetime(part[len("expires="):].strip())
                return int(dt.timestamp())
            except (ValueError, TypeError):
                return None
    return None


def load_cookies(path):
    """Read cookies.txt: `a=b; c=d` line, {"cookies": {...}} JSON, or Netscape jar."""
    with open(path) as fh:
        text = fh.read()
    raw = text.strip()
    if raw.startswith("{"):
        try:
            d = json.loads(raw)
            if isinstance(d, dict) and "cookies" in d and isinstance(d["cookies"], dict):
                return "; ".join(f"{k}={v}" for k, v in d["cookies"].items())
            if isinstance(d, dict):
                return "; ".join(f"{k}={v}" for k, v in d.items())
        except json.JSONDecodeError:
            pass
    parts, jar_rows = [], False
    for line in text.splitlines():
        line = line.removeprefix("#HttpOnly_")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) >= 7:
            jar_rows = True
            if cols[0].lower() in ("muse.ai", ".muse.ai"):
                parts.append(f"{cols[5]}={cols[6]}")
    if parts:
        return "; ".join(parts)
    if not jar_rows and ("hatch_sess=" in raw or "datr=" in raw):
        for line in raw.splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line and ";" in line:
                return line
        return " ".join(raw.split())
    raise CookieError(f"could not parse cookies file {path}")


def cookie_file_expiry(path):
    """Expiry (epoch) of hatch_sess in a cookies file, or None.

    Only Netscape files carry per-cookie dates; header and JSON
    formats have none, so they sort last.
    """
    try:
        with open(path) as fh:
            text = fh.read()
    except OSError:
        return None
    for line in text.splitlines():
        line = line.removeprefix("#HttpOnly_")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) >= 7 and cols[5] == "hatch_sess":
            try:
                return int(cols[4])
            except ValueError:
                return None
    return None


def find_cookie_files():
    """Exported cookies files, newest hatch_sess first.

    `~/.config/evx/cookies-<browser>.txt` (written by
    `evx export-cookies --browser all`) plus the legacy
    `~/cookies.txt`. Files that do not parse or have no hatch_sess
    are skipped; unknown expiry sorts last.
    """
    paths = sorted(glob.glob(os.path.join(EVX_CONFIG_DIR, "cookies-*.txt")))
    if os.path.exists(LEGACY_COOKIE_FILE):
        paths.append(LEGACY_COOKIE_FILE)
    found = []
    for path in paths:
        try:
            header = load_cookies(path)
        except (CookieError, OSError):
            continue
        if "hatch_sess=" not in header:
            continue
        found.append((path, cookie_file_expiry(path)))
    found.sort(key=lambda item: item[1] or 0, reverse=True)
    return found


def save_cookies(header, path):
    """Save the cookie header with mode 0600. Never print the value."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, (header + "\n").encode())
    finally:
        os.close(fd)


def write_netscape_cookies(jar, path):
    """Write the jar as a Netscape cookies.txt (mode 0600).

    The format the browser extension exports, and the one
    `load_cookies` already parses back. Only muse.ai rows are ever in
    the jar. Rows whose value contains a tab or newline are skipped:
    they cannot be represented in this format.
    """
    lines = ["# Netscape HTTP Cookie File",
             "# Exported by evx (muse.ai only)"]
    for c in jar:
        value = c.get("value") or ""
        if "\t" in value or "\r" in value or "\n" in value:
            continue
        domain = c.get("domain", "")
        lines.append("\t".join([
            domain,
            "TRUE" if domain.startswith(".") else "FALSE",
            c.get("path") or "/",
            "TRUE" if c.get("secure") else "FALSE",
            str(int(c.get("expires") or 0)),
            c.get("name", ""),
            value]))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, ("\n".join(lines) + "\n").encode())
    finally:
        os.close(fd)
    return path


def save_session_meta(meta, path):
    """Save session metadata (vm_id, expiry) with mode 0600.

    Metadata only, never cookie or token values.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(meta, indent=2).encode())
    finally:
        os.close(fd)


def load_session_meta(path):
    """Read session metadata, or {} if missing."""
    try:
        with open(path) as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}
