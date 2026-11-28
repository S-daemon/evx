"""Read the muse.ai login from any common browser.

Two mechanisms, depending on the browser and the OS:

- Direct database read: Firefox everywhere (plain values), and
  Chromium browsers on Linux/macOS (values are AES-128-CBC with a key
  derived from the OS keychain, or from the "peanuts" fallback password
  when no keyring is configured).
- Chrome DevTools Protocol (CDP): Chromium on Windows, where cookies
  use app-bound encryption that only the browser itself can undo. The
  browser must run with --remote-debugging-port=9222; evx then asks
  the browser for its own cookies.

Only muse.ai rows are ever read. Cookie values are never printed.
"""
import glob
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

from .cookies import CookieError

CHROMIUM_SQL = ("SELECT host_key, name, path, is_secure, expires_utc, value, encrypted_value "
                "FROM cookies WHERE host_key IN ('muse.ai', '.muse.ai')")

# name -> (config dir relative to home, keychain service, keychain account)
# The same layout is used on Linux (~/.config/<dir>), macOS
# (~/Library/Application Support/<dir>) and Windows (%LOCALAPPDATA%/<dir>).
CHROMIUM_BROWSERS = {
    "chrome": ("Google/Chrome", "Chrome Safe Storage", "Chrome"),
    "brave": ("BraveSoftware/Brave-Browser", "Brave Safe Storage", "Brave"),
    "edge": ("Microsoft/Edge", "Microsoft Edge Safe Storage", "Microsoft Edge"),
    "chromium": ("Chromium", "Chromium Safe Storage", "Chromium"),
    "arc": ("Arc/User Data", "Arc Safe Storage", "Arc"),
}


def _config_bases():
    """Base dirs where browsers keep their profiles, per platform."""
    home = os.path.expanduser("~")
    bases = []
    if sys.platform == "darwin":
        bases.append(os.path.join(home, "Library", "Application Support"))
    elif sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        if local:
            bases.append(local)
    else:  # Linux, including WSL
        bases.append(os.path.join(home, ".config"))
        # WSL: the Windows browsers live under /mnt/c.
        for user_dir in glob.glob("/mnt/c/Users/*"):
            local = os.path.join(user_dir, "AppData", "Local")
            if os.path.isdir(local):
                bases.append(local)
    return bases


def chromium_profiles(names=None):
    """(browser, profile, cookies-db path) for every Chromium profile found.

    On Linux/macOS the profiles sit directly under the browser's data
    dir (e.g. ~/.config/google-chrome/Default). On Windows they sit one
    level deeper, under "User Data" (e.g. %LOCALAPPDATA%\\Microsoft\\Edge\\
    User Data\\Default). Both layouts are searched.
    """
    found = []
    for name in names or CHROMIUM_BROWSERS:
        data_dir = CHROMIUM_BROWSERS[name][0]
        for base in _config_bases():
            root = os.path.join(base, data_dir)
            if not os.path.isdir(root):
                continue
            containers = [root]
            user_data = os.path.join(root, "User Data")
            if os.path.isdir(user_data):
                containers.append(user_data)
            for container in containers:
                try:
                    profiles = sorted(os.listdir(container))
                except OSError:
                    continue
                for profile in profiles:
                    if profile != "Default" and not profile.startswith("Profile "):
                        continue
                    for rel in ("Network/Cookies", "Cookies"):
                        path = os.path.join(container, profile, rel)
                        if os.path.isfile(path):
                            found.append((name, profile, path))
                            break
    return found


def _aes_cbc_decrypt(key, iv, data):
    """AES-128-CBC decrypt. Prefers `cryptography`, falls back to openssl CLI."""
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives import padding
        cipher = Cipher(algorithms.AES(key), modes.CBC(iv))
        out = cipher.decryptor().update(data) + cipher.decryptor().finalize()
        unpadder = padding.PKCS7(128).unpadder()
        return unpadder.update(out) + unpadder.finalize()
    except ImportError:
        pass
    try:
        r = subprocess.run(
            ["openssl", "enc", "-d", "-aes-128-cbc",
             "-K", key.hex(), "-iv", iv.hex()],
            input=data, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise CookieError(f"no AES backend available ({e})")
    if r.returncode != 0:
        raise CookieError("openssl could not decrypt the cookie")
    return r.stdout


def _linux_key(browser):
    """Chromium key on Linux: Secret Service, else the 'peanuts' fallback.

    Chromium on Linux derives the key with PBKDF2-HMAC-SHA1, salt
    "saltysalt", ONE iteration (macOS uses 1003), 16 bytes.
    """
    app = {"chrome": "chrome", "chromium": "chromium",
           "brave": "Brave", "edge": "Microsoft Edge"}.get(browser, browser)
    password = None
    try:
        r = subprocess.run(["secret-tool", "lookup", "application", app],
                           capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            password = r.stdout.strip().encode()
    except (OSError, subprocess.TimeoutExpired):
        pass
    if password is None:
        password = b"peanuts"  # Chromium's fallback when no keyring exists
    return hashlib.pbkdf2_hmac("sha1", password, b"saltysalt", 1, 16)


def _macos_key(browser):
    """Chromium key on macOS: PBKDF2-HMAC-SHA1, 1003 iterations."""
    _, service, account = CHROMIUM_BROWSERS[browser]
    try:
        r = subprocess.run(["security", "find-generic-password", "-w",
                            "-s", service, "-a", account],
                           capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        raise CookieError("timed out waiting for the macOS keychain prompt")
    except OSError as e:
        raise CookieError(f"could not read '{service}' from the keychain ({e})")
    if r.returncode != 0:
        raise CookieError(f"could not read '{service}' from the keychain")
    return hashlib.pbkdf2_hmac("sha1", r.stdout.strip().encode(), b"saltysalt", 1003, 16)


def _decrypt_value(blob, key, host):
    if blob[:3] not in (b"v10", b"v11"):
        raise CookieError("unknown cookie encryption format")
    plain = _aes_cbc_decrypt(key, b" " * 16, bytes(blob[3:]))
    # Chromium 130+ prefixes the value with SHA-256 of the host.
    if plain[:32] == hashlib.sha256(host.encode()).digest():
        plain = plain[32:]
    try:
        return plain.decode("utf-8")
    except UnicodeDecodeError:
        raise CookieError("cookie decrypted to garbage; wrong key?")


def _expires(chrome_us):
    # Chromium counts microseconds from 1601-01-01; 0 is a session cookie.
    return int(chrome_us / 1e6 - 11644473600) if chrome_us else 0


def _chromium_rows(path):
    """muse.ai rows from a copy of the database (the browser locks the original)."""
    try:
        with tempfile.TemporaryDirectory(prefix="evx-cookies-") as tmp:  # mode 0700
            copy = os.path.join(tmp, "Cookies")
            shutil.copy(path, copy)
            for suffix in ("-wal", "-shm"):
                src = path + suffix
                if os.path.isfile(src):
                    shutil.copy(src, copy + suffix)
            db = sqlite3.connect(copy)
            try:
                return db.execute(CHROMIUM_SQL).fetchall()
            finally:
                db.close()
    except (OSError, sqlite3.Error) as e:
        raise CookieError(f"could not read {path}: {e}")


def read_chromium_cookies(browser="auto"):
    """(jar, source) from the Chromium profile with the newest muse.ai login."""
    if sys.platform == "win32":
        raise CookieError("on Windows, read Chromium cookies over CDP "
                          "(start the browser with --remote-debugging-port=9222)")
    names = None if browser == "auto" else [browser]
    stores = chromium_profiles(names)
    if not stores:
        raise CookieError("no Chromium-based browser profile found")
    now = time.time()
    logged_in, errors = [], []
    for name, profile, path in stores:
        try:
            rows = [r for r in _chromium_rows(path) if not r[4] or _expires(r[4]) > now]
        except CookieError as e:
            errors.append(str(e))
            continue
        if any(r[1] == "hatch_sess" for r in rows):
            logged_in.append((max(r[4] for r in rows if r[1] == "hatch_sess"),
                              name, profile, rows))
    keys = {}
    for _, name, profile, rows in sorted(logged_in, key=lambda t: t[0], reverse=True):
        try:
            if name not in keys:
                if sys.platform == "darwin":
                    keys[name] = _macos_key(name)
                else:
                    keys[name] = _linux_key(name)
            key = keys[name]
            jar = []
            for host, cname, cpath, secure, expires, value, blob in rows:
                jar.append({"name": cname, "domain": host, "path": cpath or "/",
                            "secure": bool(secure), "expires": _expires(expires),
                            "value": _decrypt_value(blob, key, host) if blob else value})
            if any(c["name"] == "hatch_sess" and c["value"] for c in jar):
                return jar, f"{name} ({profile})"
        except CookieError as e:
            errors.append(f"{name} ({profile}): {e}")
    if errors:
        raise CookieError("; ".join(errors))
    raise CookieError("no muse.ai login (hatch_sess) in Chromium browsers")


# -- Chrome DevTools Protocol (Windows, where the DB is app-bound) ---------

def _cdp_hosts():
    """Hosts to try for the CDP port: loopback, then the Windows host.

    Under WSL the browser runs on the Windows host, not inside Linux.
    Localhost forwarding usually makes 127.0.0.1 work, but when it does
    not, the Windows host IP is the nameserver in /etc/resolv.conf.
    """
    hosts = ["127.0.0.1"]
    try:
        with open("/etc/resolv.conf") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[0] == "nameserver" \
                        and parts[1] not in hosts:
                    hosts.append(parts[1])
    except OSError:
        pass
    return hosts


def _cdp_get_cookies_from(host, port):
    """(jar, source) from one CDP host. Raises CookieError on failure."""
    from urllib.parse import urlparse, urlunparse
    from curl_cffi import requests as rq
    from curl_cffi.requests import WebSocket, CurlWsFlag
    try:
        targets = rq.get(f"http://{host}:{port}/json/list", timeout=5).json()
    except Exception as e:  # noqa: BLE001
        raise CookieError(f"no browser reachable on CDP {host}:{port} ({e})")
    page = next((t for t in targets if t.get("type") == "page"), None)
    if not page:
        raise CookieError("CDP has no page target to talk to")
    ws_url = page["webSocketDebuggerUrl"]
    # The browser reports its own loopback address; when we reached it
    # through another host (WSL -> Windows), use that host instead.
    parts = urlparse(ws_url)
    if parts.hostname != host or (parts.port or port) != port:
        ws_url = urlunparse(parts._replace(netloc=f"{host}:{port}"))
    ws = WebSocket()
    try:
        ws.connect(ws_url, timeout=10)
        # CDP is JSON over TEXT frames. curl_cffi defaults to BINARY,
        # which Edge's DevTools server rejects by closing the connection.
        ws.send(json.dumps({"id": 1, "method": "Network.enable"}),
                flags=CurlWsFlag.TEXT)
        ws.recv(timeout=10)
        ws.send(json.dumps({"id": 2, "method": "Network.getAllCookies"}),
                flags=CurlWsFlag.TEXT)
        raw, _ = ws.recv(timeout=10)
        data = json.loads(raw)
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass
    cookies = (data.get("result") or {}).get("cookies") or []
    jar = [{"name": c["name"], "domain": c["domain"], "path": c.get("path", "/"),
            "secure": bool(c.get("secure")),
            "expires": int(c.get("expires", 0) or 0), "value": c.get("value", "")}
           for c in cookies
           if c.get("domain") in ("muse.ai", ".muse.ai")]
    now = time.time()
    jar = [c for c in jar if not c["expires"] or c["expires"] > now]
    if not any(c["name"] == "hatch_sess" and c["value"] for c in jar):
        raise CookieError("no muse.ai login (hatch_sess) in the running browser")
    return jar, f"cdp ({host}:{port})"


def _ws_call(ws, call_id, method, params=None, session_id=None):
    """One CDP call over an open WebSocket; returns the result dict."""
    from curl_cffi.requests import CurlWsFlag
    msg = {"id": call_id, "method": method}
    if params is not None:
        msg["params"] = params
    if session_id is not None:
        msg["sessionId"] = session_id
    # CDP is JSON over TEXT frames. curl_cffi defaults to BINARY, which
    # Edge's DevTools server rejects by closing the connection.
    ws.send(json.dumps(msg), flags=CurlWsFlag.TEXT)
    while True:
        try:
            raw, _ = ws.recv(timeout=10)
        except Exception as e:  # noqa: BLE001
            raise CookieError(f"CDP {method} timed out ({e})")
        data = json.loads(raw)
        if data.get("id") == call_id:
            if "error" in data:
                raise CookieError(f"CDP {method} failed: {data['error']}")
            return data.get("result") or {}


def _cdp_get_cookies_via_browser_ws(host, port, ws_path):
    """(jar, source) through the browser WebSocket, no HTTP endpoints.

    Some Edge builds answer 404 on every /json/* endpoint while the
    WebSocket from the DevToolsActivePort file still works. Lists the
    targets, attaches to the muse.ai page and reads its cookies.
    """
    from curl_cffi.requests import WebSocket
    ws_url = f"ws://{host}:{port}{ws_path}"
    ws = WebSocket()
    try:
        try:
            ws.connect(ws_url, timeout=10)
        except Exception as e:  # noqa: BLE001
            raise CookieError(f"could not open the browser WebSocket ({e})")
        call_id = 0

        def call(method, params=None, session_id=None):
            nonlocal call_id
            call_id += 1
            return _ws_call(ws, call_id, method, params, session_id)

        try:
            targets = call("Target.getTargets").get("targetInfos", [])
            if not isinstance(targets, list):
                targets = []
            # The page target normally carries "id"; some Edge builds
            # list it under "targetId" instead. Never index it blindly:
            # a missing key used to crash here as KeyError('id').
            page = next((t for t in targets
                         if isinstance(t, dict)
                         and t.get("type") == "page"
                         and (t.get("id") or t.get("targetId"))
                         and "muse.ai" in (t.get("url") or "")), None)
            if page is None:
                seen = ", ".join(
                    f"{t.get('type')}/{str(t.get('url', ''))[:40]}"
                    for t in targets[:8] if isinstance(t, dict))
                raise CookieError(
                    f"no usable muse.ai page open in the browser "
                    f"({len(targets)} targets: {seen or 'none'})")
            target_id = page.get("id") or page.get("targetId")
            session = call("Target.attachToTarget",
                           {"targetId": target_id, "flatten": True}).get("sessionId")
            if not session:
                raise CookieError("could not attach to the muse.ai tab")
            try:
                call("Network.enable", session_id=session)
                cookies = call("Network.getAllCookies",
                               session_id=session).get("cookies", [])
            finally:
                try:
                    call("Target.detachFromTarget", {"sessionId": session})
                except CookieError:
                    pass
        except CookieError:
            raise
        except Exception as e:  # noqa: BLE001
            raise CookieError(f"browser WebSocket failed ({e})")
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass
    jar = [{"name": c["name"], "domain": c["domain"], "path": c.get("path", "/"),
            "secure": bool(c.get("secure")),
            "expires": int(c.get("expires", 0) or 0), "value": c.get("value", "")}
           for c in cookies
           if c.get("domain") in ("muse.ai", ".muse.ai")]
    now = time.time()
    jar = [c for c in jar if not c["expires"] or c["expires"] > now]
    if not any(c["name"] == "hatch_sess" and c["value"] for c in jar):
        raise CookieError("no muse.ai login (hatch_sess) in the running browser")
    return jar, f"cdp browser ws ({host}:{port})"


def _browser_ws_call(host, port, ws_path, method, params=None):
    """One CDP call over the browser WebSocket; returns the result dict."""
    from curl_cffi.requests import WebSocket
    ws_url = f"ws://{host}:{port}{ws_path}"
    ws = WebSocket()
    try:
        try:
            ws.connect(ws_url, timeout=10)
        except Exception as e:  # noqa: BLE001
            raise CookieError(f"could not open the browser WebSocket ({e})")
        try:
            return _ws_call(ws, 1, method, params)
        except CookieError:
            raise
        except Exception as e:  # noqa: BLE001
            raise CookieError(f"browser WebSocket failed ({e})")
    finally:
        try:
            ws.close()
        except Exception:  # noqa: BLE001
            pass


def list_targets_ws(host, port, ws_path):
    """Target list from the browser WebSocket (no HTTP endpoints)."""
    result = _browser_ws_call(host, port, ws_path, "Target.getTargets")
    targets = result.get("targetInfos", [])
    return targets if isinstance(targets, list) else []


def create_target_ws(host, port, ws_path, url):
    """Open a tab at url through the browser WebSocket; returns targetId."""
    result = _browser_ws_call(host, port, ws_path, "Target.createTarget",
                              {"url": url})
    target_id = result.get("targetId")
    if not target_id:
        raise CookieError("Target.createTarget returned no targetId")
    return target_id


def _user_data_dirs():
    """User Data dirs of every Chromium profile found (deduped)."""
    dirs = []
    for _name, _profile, db_path in chromium_profiles():
        # DB path is <User Data>/<Profile>/Network/Cookies.
        d = db_path
        for _ in range(3):
            d = os.path.dirname(d)
        if d not in dirs:
            dirs.append(d)
    return dirs


def devtools_browser_targets():
    """(port, ws_path, user-data-dir) from DevToolsActivePort files.

    Line 1 is the port, line 2 is the browser WebSocket path
    (/devtools/browser/<guid>). This is the endpoint Puppeteer and the
    DevTools MCP server connect to directly.
    """
    found = []
    for d in _user_data_dirs():
        try:
            with open(os.path.join(d, "DevToolsActivePort")) as fh:
                lines = fh.read().splitlines()
            port = int(lines[0].strip())
            path = lines[1].strip()
        except (OSError, ValueError, IndexError):
            continue
        if (port, path, d) not in found:
            found.append((port, path, d))
    return found


def devtools_active_ports():
    """(port, user-data-dir) pairs from DevToolsActivePort files.

    Chromium writes this file in the User Data dir when remote debugging
    is active; its first line is the port. This is how tools discover
    the port when it is not the usual 9222 (e.g. enabled from
    edge://inspect instead of the command line).
    """
    return [(p, d) for p, _path, d in devtools_browser_targets()]


def _get_json(url):
    """(parsed JSON, '') from a GET, or (None, reason)."""
    from curl_cffi import requests as rq
    try:
        r = rq.get(url, timeout=3)
        return r.json(), ""
    except Exception as e:  # noqa: BLE001
        return None, (str(e) or type(e).__name__)[:160]


def _probe(host, port):
    """(True, '') when the CDP endpoint answers; else (False, reason).

    Tries /json/version first, then /json/list: some Edge builds serve
    the targets list but answer 404 with an empty body on /json/version.
    """
    base = f"http://{host}:{port}"
    data, reason = _get_json(base + "/json/version")
    if data is not None:
        return True, ""
    data, reason2 = _get_json(base + "/json/list")
    if isinstance(data, list):
        return True, ""
    return False, reason2 or reason


def find_cdp_endpoint(port=9222, host=None):
    """(host, port) of a live CDP endpoint, or raise CookieError.

    Tries the requested port first (loopback, then the Windows host
    under WSL), then any port recorded in a DevToolsActivePort file.
    The error names every host tried and why it failed, so a refused
    connection is not confused with an empty reply.
    """
    hosts = [host] if host else _cdp_hosts()
    candidates = [(h, port) for h in hosts]
    for p, _d in devtools_active_ports():
        if p != port:
            candidates.extend((h, p) for h in hosts)
    tried = []
    for h, p in candidates:
        ok, reason = _probe(h, p)
        if ok:
            return h, p
        tried.append(f"{h}:{p} ({reason})")
    raise CookieError(
        f"no browser reachable on CDP port {port} (tried {', '.join(tried)}); "
        "start it with --remote-debugging-port=9222, or enable remote "
        "debugging in edge://inspect")


def cdp_get_cookies(port=9222, host=None):
    """(jar, source) by asking a running Chromium browser over CDP.

    The browser must run with --remote-debugging-port=9222. The browser
    decrypts its own cookies, so app-bound encryption is not a problem.
    When `host` is not given, loopback is tried first, then the Windows
    host IP (WSL). When the requested port does not answer, any port
    recorded in a DevToolsActivePort file is tried. When every /json/*
    endpoint answers 404 (some Edge builds), the browser WebSocket from
    the DevToolsActivePort file is used instead.
    """
    http_err = None
    try:
        host, port = find_cdp_endpoint(port, host)
        return _cdp_get_cookies_from(host, port)
    except CookieError as e:
        # The `as` target is deleted when the block exits, so keep a copy.
        http_err = e
    hosts = [host] if host else _cdp_hosts()
    targets = devtools_browser_targets()
    targets.sort(key=lambda t: t[0] != port)
    ws_errors = []
    for p, path, _d in targets:
        for h in hosts:
            try:
                return _cdp_get_cookies_via_browser_ws(h, p, path)
            except CookieError as e:
                ws_errors.append(f"{h}:{p}{path} ({e})")
                continue
    detail = ("; browser WebSocket also failed: " + "; ".join(ws_errors)
              if ws_errors else "; no DevToolsActivePort file found")
    raise CookieError(
        f"no browser reachable on CDP port {port} ({http_err}){detail}")


def read_any_browser(cdp_host=None):
    """(jar, source) from whichever common browser has the newest login.

    Tries Firefox, then every Chromium profile, then CDP. Only the jar
    with the newest unexpired hatch_sess wins.
    """
    from .cookies import read_firefox_cookies
    best, errors = None, []

    def consider(jar, source):
        nonlocal best
        sess = [c["expires"] or float("inf") for c in jar
                if c["name"] == "hatch_sess" and c["value"]]
        if sess and (best is None or max(sess) > best[0]):
            best = (max(sess), jar, source)

    try:
        jar, source = read_firefox_cookies()
        consider(jar, source)
    except CookieError as e:
        errors.append(str(e))
    try:
        jar, source = read_chromium_cookies()
        consider(jar, source)
    except CookieError as e:
        errors.append(str(e))
    try:
        jar, source = cdp_get_cookies(cdp_host=cdp_host)
        consider(jar, source)
    except CookieError as e:
        errors.append(str(e))
    if best:
        return best[1], best[2]
    raise CookieError("; ".join(errors) or "no browser has a muse.ai login")
