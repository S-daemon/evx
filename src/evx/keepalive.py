"""Keep the muse.ai session alive by actually opening the page.

The server only extends the session when the browser really loads
muse.ai. So every few days evx opens the page once, lets it load, and
closes it again — then re-imports the refreshed cookies.

How the page is opened, in order of preference:
  1. CDP: if a Chromium browser runs with --remote-debugging-port=9222,
     open a tab, wait, close it. The user sees a tab flash briefly.
  2. Headless: if no browser is running, launch headless Chrome with
     the real profile to load the page once. Nothing is shown at all.
     (Only when the browser is NOT running: a second instance cannot
     share a locked profile.)
  3. Otherwise: fail with guidance instead of guessing.

A toast notification is shown first (notify-send on Linux) so the user
is never surprised by a tab opening on its own. Nothing is ever done
silently in a visible window.
"""
import json
import os
import shutil
import subprocess
import sys
import time

MUSE_URL = "https://muse.ai/"


class KeepaliveError(RuntimeError):
    pass


def notify(title, message):
    """Toast notification when possible; silent no-op otherwise."""
    if shutil.which("notify-send"):
        try:
            subprocess.run(["notify-send", "--app-name=evx", title, message],
                           timeout=5, check=False)
            return True
        except (OSError, subprocess.TimeoutExpired):
            return False
    return False


def chrome_binaries():
    """(binary path, kind) for every Chromium binary found."""
    found = []
    for name in ("google-chrome", "google-chrome-stable", "chromium",
                 "chromium-browser", "microsoft-edge", "brave-browser"):
        path = shutil.which(name)
        if path:
            found.append((path, name))
    # WSL: the Windows browsers.
    for base in ("/mnt/c/Program Files/Google/Chrome/Application/chrome.exe",
                 "/mnt/c/Program Files (x86)/Google/Chrome/Application/chrome.exe",
                 "/mnt/c/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
                 "/mnt/c/Program Files/Microsoft/Edge/Application/msedge.exe"):
        if os.path.isfile(base):
            found.append((base, os.path.basename(base)))
    return found


def _cdp_get(port, path, host="127.0.0.1"):
    from curl_cffi import requests as rq
    r = rq.get(f"http://{host}:{port}{path}", timeout=5)
    if r.status_code != 200:
        raise KeepaliveError(f"CDP {path} -> {r.status_code}")
    return r.json()


def _cdp_put(port, path, host="127.0.0.1"):
    from curl_cffi import requests as rq
    r = rq.put(f"http://{host}:{port}{path}", timeout=10)
    if r.status_code != 200:
        raise KeepaliveError(f"CDP {path} -> {r.status_code}")
    return r.json()


def _first_cdp_host(port=9222):
    """First CDP host that answers, or None (loopback, then Windows host)."""
    from .browsers import _cdp_hosts
    for host in _cdp_hosts():
        try:
            _cdp_get(port, "/json/version", host)
            return host
        except Exception:  # noqa: BLE001
            continue
    return None


def cdp_available(port=9222, host=None):
    """True when a Chromium browser answers on the CDP port."""
    if host is not None:
        try:
            _cdp_get(port, "/json/version", host)
            return True
        except Exception:  # noqa: BLE001
            return False
    return _first_cdp_host(port) is not None


def open_via_cdp(port=9222, url=MUSE_URL, wait_s=20, host=None):
    """Open the page in a tab of the running browser, wait, close it."""
    import urllib.parse
    host = host or _first_cdp_host(port)
    if host is None:
        raise KeepaliveError("no browser answers on the CDP port")
    target = _cdp_put(port, "/json/new?" + urllib.parse.urlencode({"url": url}), host)
    target_id = target.get("id")
    if not target_id:
        raise KeepaliveError("CDP did not return a tab id")
    try:
        time.sleep(wait_s)
    finally:
        try:
            _cdp_get(port, f"/json/close/{target_id}", host)
        except Exception:  # noqa: BLE001
            pass
    return {"method": "cdp", "tab": target_id, "host": host}


def open_headless(url=MUSE_URL, wait_s=20):
    """Load the page once in headless Chrome with the real profile.

    Only safe when no browser instance is running (profile lock).
    Returns the method used. Raises KeepaliveError when it cannot run.
    """
    from .browsers import chromium_profiles
    if cdp_available():
        raise KeepaliveError("a browser is already running; use CDP instead")
    profiles = chromium_profiles()
    if not profiles:
        raise KeepaliveError("no Chromium profile found for headless load")
    binaries = chrome_binaries()
    if not binaries:
        raise KeepaliveError("no Chromium binary found")
    binary, _ = binaries[0]
    # DB path is <User Data>/<Profile>/Network/Cookies, so three dirnames
    # up is the User Data dir.
    user_data_dir = profiles[0][2]
    for _ in range(3):
        user_data_dir = os.path.dirname(user_data_dir)
    cmd = [binary, "--headless=new", "--disable-gpu", "--no-first-run",
           "--no-default-browser-check",
           f"--user-data-dir={user_data_dir}",
           f"--virtual-time-budget={int(wait_s * 1000)}", url]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=wait_s + 30)
    except subprocess.TimeoutExpired:
        raise KeepaliveError("headless load timed out")
    except OSError as e:
        raise KeepaliveError(f"could not launch headless browser ({e})")
    if r.returncode != 0:
        raise KeepaliveError(f"headless load exited {r.returncode}")
    return {"method": "headless", "binary": binary}


def keepalive(wait_s=20, cdp_port=9222, do_notify=True, refresh_fn=None,
              cdp_host=None):
    """Open muse.ai once, then re-import the refreshed cookies.

    Returns {"opened": {...}, "refresh": {...}}. `refresh_fn` is injected
    in tests; by default it is login.refresh_session.
    """
    if refresh_fn is None:
        from .login import refresh_session
        refresh_fn = refresh_session
    if do_notify:
        notify("evx", "Refreshing your muse.ai session — opening the page briefly.")
    opened = None
    errors = []
    if cdp_available(cdp_port, cdp_host):
        try:
            opened = open_via_cdp(cdp_port, wait_s=wait_s, host=cdp_host)
        except KeepaliveError as e:
            errors.append(f"cdp: {e}")
    if opened is None:
        try:
            opened = open_headless(wait_s=wait_s)
        except KeepaliveError as e:
            errors.append(f"headless: {e}")
    if opened is None:
        raise KeepaliveError("could not open the page (" + "; ".join(errors) + "). "
                             "Run the browser with --remote-debugging-port=9222, "
                             "or close it first so headless can use the profile.")
    rep = refresh_fn()
    if do_notify:
        days = rep.get("days_left")
        notify("evx", "Session refreshed." +
               (f" {days} days left." if days is not None else ""))
    return {"opened": opened, "refresh": rep}


def systemd_units(python, interval_days=3):
    """(service, timer) unit file contents for the keepalive timer."""
    service = ("[Unit]\nDescription=Keep the evx muse.ai session alive\n\n"
               "[Service]\nType=oneshot\n"
               f"ExecStart={python} -m evx keepalive\n")
    timer = ("[Unit]\nDescription=Open muse.ai every 3 days to keep the session alive\n\n"
             "[Timer]\nOnBootSec=10min\n"
             f"OnUnitActiveSec={interval_days}d\nPersistent=true\n\n"
             "[Install]\nWantedBy=timers.target\n")
    return service, timer


def cron_line(python):
    """Crontab line: keepalive every 3 days at 09:00."""
    return f"0 9 */3 * * {python} -m evx keepalive  # evx: keep muse.ai session alive"
