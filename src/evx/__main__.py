"""Minimal CLI: `python -m evx login`, `send`, `status`, `refresh`,
`daemon`, `export-cookies`.

Never prints cookies or tokens. It only says whether the login works
and which VM you got. JSON on stdout, errors on stderr. `evx send`
prints the chat reply as plain text instead.
"""
import argparse
import json
import sys

from . import __version__
from .cookies import CookieError, load_cookies, read_firefox_cookies, jar_to_header, save_cookies, load_session_meta
from .login import (AuthError, VMUnavailable, DEFAULT_COOKIE_FILE, DEFAULT_META_FILE,
                    login, login_from_file, login_from_firefox, status,
                    refresh_session, run_daemon)


def _out(obj):
    print(json.dumps(obj, indent=2))


def _err(msg):
    print(f"evx: {msg}", file=sys.stderr)


def _jar_from_browser(browser, cdp_host=None):
    """(jar, source) from the requested browser (auto = newest login wins)."""
    from .cookies import read_firefox_cookies
    from .browsers import read_chromium_cookies, cdp_get_cookies, read_any_browser
    if browser == "firefox":
        return read_firefox_cookies()
    if browser == "cdp":
        return cdp_get_cookies(host=cdp_host)
    if browser in ("chrome", "brave", "edge", "chromium", "arc"):
        return read_chromium_cookies(browser)
    return read_any_browser(cdp_host=cdp_host)


def _header_from_browser(browser, cdp_host=None):
    """Cookie header from the requested browser (auto = newest login wins)."""
    from .cookies import jar_to_header
    jar, source = _jar_from_browser(browser, cdp_host)
    return jar_to_header(jar), source


def _ensure_muse_ai_tab(cdp_host=None, sleep_fn=None):
    """Make sure a muse.ai tab is open in the running browser.

    Returns True when a tab is open (or was just opened). Talks to the
    browser WebSocket, so it works even when /json/* 404s. The page
    needs a few seconds to load and set its cookies, so a newly
    opened tab waits before returning.
    """
    import time as _time
    from .browsers import (devtools_browser_targets, list_targets_ws,
                           create_target_ws, _cdp_hosts)
    if sleep_fn is None:
        sleep_fn = _time.sleep
    hosts = [cdp_host] if cdp_host else _cdp_hosts()
    for port, path, _d in devtools_browser_targets():
        for host in hosts:
            try:
                targets = list_targets_ws(host, port, path)
            except CookieError:
                continue
            if any(isinstance(t, dict) and t.get("type") == "page"
                   and "muse.ai" in (t.get("url") or "")
                   for t in targets):
                return True
            try:
                create_target_ws(host, port, path, "https://muse.ai/")
            except CookieError:
                continue
            sleep_fn(8)
            return True
    return False


def _open_muse_ai_in_default_browser(sleep_fn=None):
    """Open https://muse.ai/ in the OS default browser.

    Returns True when the browser was launched (the page still needs
    seconds to load, so it waits before returning).
    """
    import time as _time
    import webbrowser
    if sleep_fn is None:
        sleep_fn = _time.sleep
    try:
        launched = bool(webbrowser.open("https://muse.ai/"))
    except Exception:  # noqa: BLE001
        return False
    if launched:
        sleep_fn(10)
    return launched


def _attempt_login(args):
    """(session, source, cookies) from the current browser/files state.

    Returns (None, None, None) when no source holds a working session.
    Raises VMUnavailable when the cookies are fine but the VM is down
    (opening a tab will not fix that).
    """
    candidates = []
    try:
        cookies, source = _header_from_browser(args.browser, args.cdp_host)
        candidates.append((cookies, source))
    except CookieError as e:
        if args.browser != "auto":
            _err(f"could not read the browser session: {e}")
            return None, None, None
        _err(f"no browser session ({e}); trying exported cookies files")
    if args.browser == "auto":
        candidates.extend(_file_candidates())
    for cookies, source in candidates:
        if "hatch_sess=" not in cookies:
            continue
        try:
            return login(cookies, vm_id=args.vm_id), source, cookies
        except AuthError:
            continue
    return None, None, None


def cmd_login(args):
    """Log in: try the browsers, CDP and the exported files, then fix it.

    When no source works and the browser was not pinned, evx opens a
    muse.ai tab itself (through the browser WebSocket, or the default
    browser) and tries again. Use --no-open to skip that step.
    The working session is saved to ~/.config/evx/cookies.txt.
    """
    if args.firefox:
        args.browser = "firefox"
    if args.cookie_file:
        try:
            cookies = load_cookies(args.cookie_file)
        except (CookieError, OSError) as e:
            _err(str(e))
            return 2
        if "hatch_sess=" not in cookies:
            _err("that file has no hatch_sess")
            return 2
        save_cookies(cookies, DEFAULT_COOKIE_FILE)
        cookies = load_cookies(DEFAULT_COOKIE_FILE)
        try:
            sess = login(cookies, vm_id=args.vm_id)
        except VMUnavailable as e:
            _err(str(e))
            return 3
        except AuthError as e:
            _err(str(e))
            return 2
        _out({"ok": True, "vm_id": sess.vm_id})
        return 0
    if args.browser == "cookies":
        return _login_from_files(args)
    try:
        sess, source, cookies = _attempt_login(args)
    except VMUnavailable as e:
        _err(str(e))
        return 3
    if sess is None and args.browser == "auto" and not args.no_open:
        _err("no working session; opening muse.ai and trying again")
        fixed = _ensure_muse_ai_tab(cdp_host=args.cdp_host)
        if not fixed:
            fixed = _open_muse_ai_in_default_browser()
        if fixed:
            try:
                sess, source, cookies = _attempt_login(args)
            except VMUnavailable as e:
                _err(str(e))
                return 3
    if sess is None:
        _err("no working session found (sign in to muse.ai in the browser, "
             "then run `evx login` again; `evx doctor` says what is missing)")
        return 2
    save_cookies(cookies, DEFAULT_COOKIE_FILE)
    _err(f"session saved from {source}")
    _out({"ok": True, "vm_id": sess.vm_id})
    return 0


def _login_from_files(args):
    """Log in from the exported cookies files, newest first."""
    from .login import login_from_cookie_files
    try:
        sess, header, source = login_from_cookie_files(vm_id=args.vm_id)
    except AuthError as e:
        _err(str(e))
        return 2
    except VMUnavailable as e:
        _err(str(e))
        return 3
    save_cookies(header, DEFAULT_COOKIE_FILE)
    _err(f"session saved from {source}")
    _out({"ok": True, "vm_id": sess.vm_id})
    return 0


def _file_candidates():
    """[(header, origin)] from the exported cookies files, newest first."""
    from .cookies import find_cookie_files, load_cookies
    out = []
    for path, _expiry in find_cookie_files():
        try:
            out.append((load_cookies(path), f"file {path}"))
        except (CookieError, OSError):
            continue
    return out


def cmd_export_cookies(args):
    """Write the browser's muse.ai cookies as a Netscape cookies.txt.

    The same file the "Get cookies.txt LOCALLY" extension produces,
    without the extension: evx reads the session from the browser and
    writes it in that format, so `evx login --cookie-file` (or any
    other tool that reads cookies.txt) can use it.

    --browser all writes one file per browser to ~/.config/evx/
    (cookies-<browser>.txt) and reports which ones worked.
    """
    import os
    from .cookies import write_netscape_cookies
    if args.browser == "all":
        return _export_all(args)
    try:
        jar, source = _jar_from_browser(args.browser, args.cdp_host)
    except CookieError as e:
        _err(f"could not read the browser session: {e}")
        return 2
    if not any(c["name"] == "hatch_sess" and c.get("value") for c in jar):
        _err("the browser has no muse.ai session (hatch_sess)")
        return 2
    out = os.path.abspath(os.path.expanduser(args.output))
    try:
        write_netscape_cookies(jar, out)
    except OSError as e:
        _err(f"could not write {out}: {e}")
        return 2
    _out({"ok": True, "file": out, "source": source, "cookies": len(jar)})
    return 0


def _export_all(args):
    """One cookies.txt per browser, in ~/.config/evx/.

    Keeps going after a failure: a browser without a session (or one
    that cannot be read on this OS, like Chromium on Windows) is
    reported with the exact file to export by hand instead.
    """
    import os
    from .cookies import write_netscape_cookies, EVX_CONFIG_DIR
    out_dir = os.path.abspath(os.path.expanduser(
        args.output_dir or EVX_CONFIG_DIR))
    exported, failed = {}, {}
    for browser in ("firefox", "chrome", "brave", "edge", "chromium", "arc"):
        path = os.path.join(out_dir, f"cookies-{browser}.txt")
        try:
            jar, _source = _jar_from_browser(browser, args.cdp_host)
        except CookieError as e:
            failed[browser] = f"{e} (export by hand to {path})"
            continue
        if not any(c["name"] == "hatch_sess" and c.get("value") for c in jar):
            failed[browser] = (f"no muse.ai session (hatch_sess) "
                               f"(export by hand to {path})")
            continue
        try:
            write_netscape_cookies(jar, path)
        except OSError as e:
            failed[browser] = f"could not write {path}: {e}"
            continue
        exported[browser] = path
    _out({"ok": bool(exported), "output_dir": out_dir,
          "exported": exported, "failed": failed})
    return 0 if exported else 2


def cmd_doctor(args):
    """Diagnose the whole login pipeline and say how to fix it.

    Checks, in order: Firefox login, Chromium login, CDP endpoint,
    muse.ai tab open, exported cookies files, saved session. The
    overall "ok" means a login would work right now (a usable session
    source exists); each failing check names its fix.
    """
    import os
    from .browsers import (find_cdp_endpoint, devtools_browser_targets,
                           list_targets_ws, _cdp_hosts)
    from .cookies import find_cookie_files
    checks = []

    def check(name, ok, detail, fix=None):
        checks.append({"check": name, "ok": bool(ok),
                       "detail": detail, "fix": fix})

    try:
        _jar, source = read_firefox_cookies()
        check("firefox", True, f"login found ({source})")
    except CookieError as e:
        check("firefox", False, str(e),
              "sign in to muse.ai in Firefox, then run `evx login`")
    try:
        from .browsers import read_chromium_cookies
        _jar, source = read_chromium_cookies("auto")
        check("chromium", True, f"login found ({source})")
    except CookieError as e:
        check("chromium", False, str(e),
              "on Windows read Chromium cookies over CDP, or export "
              "by hand with `evx export-cookies --browser all`")
    try:
        host, port = find_cdp_endpoint()
        check("cdp", True, f"browser answers on {host}:{port}")
    except CookieError as e:
        check("cdp", False, str(e),
              "enable remote debugging in edge://inspect, or start the "
              "browser with --remote-debugging-port=9222")
    tab_ok, tab_detail = False, "CDP endpoint not reachable"
    for port, path, _d in devtools_browser_targets():
        for host in _cdp_hosts():
            try:
                targets = list_targets_ws(host, port, path)
            except CookieError:
                continue
            pages = [t for t in targets
                     if isinstance(t, dict) and t.get("type") == "page"]
            muse = [t for t in pages
                    if "muse.ai" in (t.get("url") or "")]
            tab_ok = bool(muse)
            tab_detail = (f"{len(muse)} muse.ai tab(s) open "
                          f"({len(targets)} targets)" if muse else
                          f"no muse.ai tab open ({len(targets)} targets)")
            break
        if tab_detail != "CDP endpoint not reachable":
            break
    check("muse-ai-tab", tab_ok, tab_detail,
          None if tab_ok else "open muse.ai in a browser tab "
                             "(or run `evx login`, it opens one)")
    files = find_cookie_files()
    if files:
        import time as _time
        newest = max(e or 0 for _p, e in files)
        left = round((newest - _time.time()) / 86400, 1) if newest else None
        check("cookies-files", True,
              f"{len(files)} file(s), newest expires in {left} days"
              if left is not None else f"{len(files)} file(s)")
    else:
        check("cookies-files", False, "no exported cookies files",
              "run `evx export-cookies --browser all`")
    try:
        cookies = load_cookies(DEFAULT_COOKIE_FILE)
        rep = status(cookies)
        check("saved-session", True,
              f"valid, vm {rep.get('vm_id')}")
    except (CookieError, OSError):
        check("saved-session", False, "no saved session",
              "run `evx login`")
    except AuthError:
        check("saved-session", False, "saved session expired",
              "run `evx login`")
    except VMUnavailable as e:
        check("saved-session", False, f"VM unavailable ({e})",
              "retry shortly; the VM may be restarting")
    except Exception as e:  # noqa: BLE001 - network etc.
        check("saved-session", False, f"could not verify ({e})",
              "check the network, then run `evx login`")
    session_sources = ("firefox", "chromium", "muse-ai-tab",
                       "cookies-files", "saved-session")
    ok = any(c["ok"] for c in checks if c["check"] in session_sources)
    _out({"ok": ok, "checks": checks})
    return 0 if ok else 1


def cmd_send(args):
    """Send one chat message and print the reply as it arrives.

    Opens the Noise tunnel to the VM (one connection per command),
    sends via chat.stream, then polls chat.history for the reply.
    Text comes from the argument or from --file.
    """
    if args.file:
        try:
            with open(args.file) as fh:
                text = fh.read()
        except OSError as e:
            _err(f"could not read {args.file}: {e}")
            return 2
    else:
        text = args.text
    if not text or not text.strip():
        _err("nothing to send (pass the message or --file)")
        return 2
    try:
        sess = login_from_file(vm_id=args.vm_id)
    except (AuthError, CookieError, OSError) as e:
        _err(f"{e} (run `evx login` first)")
        return 2
    except VMUnavailable as e:
        _err(str(e))
        return 3
    from .gateway import Gateway, GatewayError
    try:
        gw = Gateway(sess)
    except TimeoutError as e:
        _err(str(e))
        return 4
    print("Muse is thinking...", file=sys.stderr)
    try:
        replies = gw.send_message(
            text, session_id=args.session_id, wait=args.wait,
            on_reply=lambda r: print(f"\nMuse: {r['text']}"))
    except GatewayError as e:
        _err(str(e))
        return 3
    except TimeoutError as e:
        _err(str(e))
        return 4
    finally:
        gw.close()
    if not replies:
        _err(f"(no reply within {args.wait} seconds; check later)")
        return 4
    return 0


def cmd_app(args):
    """Launch the full-screen Textual app.

    Requires a saved session from `evx login` first; the login itself
    needs a browser, which the app cannot do.
    """
    try:
        sess = login_from_file(vm_id=args.vm_id)
    except (AuthError, CookieError, OSError) as e:
        _err(f"{e} (run `evx login` first)")
        return 2
    except VMUnavailable as e:
        _err(str(e))
        return 3
    from .app import EvxApp
    EvxApp(sess).run()
    return 0


def cmd_sessions(args):
    """Print the raw sessions.list response (debug helper).

    Shows every session the server returns, including the ones the app
    hides (read-only app channels) and whether the main chat is listed.
    Use it to identify what a channel entry really looks like.
    """
    try:
        sess = login_from_file(vm_id=args.vm_id)
    except (AuthError, CookieError, OSError) as e:
        _err(f"{e} (run `evx login` first)")
        return 2
    except VMUnavailable as e:
        _err(str(e))
        return 3
    from .gateway import Gateway, GatewayError
    try:
        gw = Gateway(sess)
    except TimeoutError as e:
        _err(str(e))
        return 4
    try:
        d = gw.call_json("sessions.list")
    except GatewayError as e:
        _err(str(e))
        return 3
    finally:
        gw.close()
    _out(d)
    return 0


def cmd_status(args):
    try:
        cookies = load_cookies(DEFAULT_COOKIE_FILE)
    except (CookieError, OSError):
        _err("no saved session; run `evx login` first")
        return 2
    try:
        rep = status(cookies)
    except VMUnavailable as e:
        _err(str(e))
        return 3
    except AuthError as e:
        _err(str(e))
        return 2
    meta = load_session_meta(DEFAULT_META_FILE)
    if meta.get("hatch_sess_expires"):
        import time
        rep["hatch_sess_expires"] = meta["hatch_sess_expires"]
        rep["days_left"] = round((meta["hatch_sess_expires"] - time.time()) / 86400, 1)
    _out(rep)
    return 0


def cmd_refresh(args):
    source = "file" if args.cookie_file else args.browser
    try:
        rep = refresh_session(source=source, cdp_host=args.cdp_host,
                              cookie_file=args.cookie_file or DEFAULT_COOKIE_FILE)
    except (AuthError, CookieError, OSError) as e:
        _err(str(e))
        return 2
    except VMUnavailable as e:
        _err(str(e))
        return 3
    if rep.get("warning"):
        _err(rep["warning_text"])
    _out(rep)
    return 0


def cmd_keepalive(args):
    from .keepalive import keepalive, KeepaliveError
    try:
        rep = keepalive(wait_s=args.wait, cdp_port=args.cdp_port,
                        do_notify=not args.no_notify, cdp_host=args.cdp_host)
    except KeepaliveError as e:
        _err(str(e))
        return 2
    except (AuthError, CookieError) as e:
        _err(str(e))
        return 2
    _out(rep)
    return 0


def cmd_install_keepalive(args):
    """Write the systemd timer that opens muse.ai every 3 days."""
    import os
    from .keepalive import systemd_units
    exe = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
    python = os.path.join(exe, ".venv", "bin", "python")
    if not os.path.isfile(python):
        python = os.sys.executable
    service, timer = systemd_units(python)
    unit_dir = os.path.expanduser("~/.config/systemd/user")
    os.makedirs(unit_dir, exist_ok=True)
    with open(os.path.join(unit_dir, "evx-keepalive.service"), "w") as fh:
        fh.write(service)
    with open(os.path.join(unit_dir, "evx-keepalive.timer"), "w") as fh:
        fh.write(timer)
    _out({"ok": True,
          "service": os.path.join(unit_dir, "evx-keepalive.service"),
          "timer": os.path.join(unit_dir, "evx-keepalive.timer"),
          "activate_with": "systemctl --user daemon-reload && "
                           "systemctl --user enable --now evx-keepalive.timer"})
    return 0


def cmd_install_cron(args):
    """Print the crontab line for keepalive every 3 days (WSL / no systemd)."""
    import os
    exe = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
    python = os.path.join(exe, ".venv", "bin", "python")
    if not os.path.isfile(python):
        python = os.sys.executable
    from .keepalive import cron_line
    line = cron_line(python)
    print("# Add this line with `crontab -e` to keep the session alive:")
    print(line)
    return 0


def cmd_daemon(args):
    _err(f"evx daemon: renewing every {args.interval} minutes "
         "(Ctrl-C to stop)")
    try:
        run_daemon(interval_seconds=args.interval * 60)
    except KeyboardInterrupt:
        _err("evx daemon: stopped")
        return 130
    return 0


def cmd_install_systemd(args):
    """Write the systemd timer for unattended renewal, without enabling it."""
    import os
    exe = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
    python = os.path.join(exe, ".venv", "bin", "python")
    if not os.path.isfile(python):
        python = os.sys.executable
    unit_dir = os.path.expanduser("~/.config/systemd/user")
    os.makedirs(unit_dir, exist_ok=True)
    service = (f"[Unit]\nDescription=Renew evx session (muse.ai)\n\n"
               f"[Service]\nType=oneshot\n"
               f"ExecStart={python} -m evx refresh\n")
    timer = (f"[Unit]\nDescription=Renew evx session every 30 minutes\n\n"
             f"[Timer]\nOnBootSec=5min\nOnUnitActiveSec=30min\nPersistent=true\n\n"
             f"[Install]\nWantedBy=timers.target\n")
    with open(os.path.join(unit_dir, "evx-refresh.service"), "w") as fh:
        fh.write(service)
    with open(os.path.join(unit_dir, "evx-refresh.timer"), "w") as fh:
        fh.write(timer)
    _out({"ok": True,
          "service": os.path.join(unit_dir, "evx-refresh.service"),
          "timer": os.path.join(unit_dir, "evx-refresh.timer"),
          "activate_with": "systemctl --user daemon-reload && "
                           "systemctl --user enable --now evx-refresh.timer"})
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="evx",
        description="A terminal client for your personal muse.ai agent.",
        epilog="Examples:\n"
               "  evx login                 the one-command login: tries every\n"
               "                            source, opens a muse.ai tab if needed\n"
               "  evx doctor                diagnose the login pipeline\n"
               "  evx send 'hola'            send one chat message, print the reply\n"
               "  evx send --file notes.md   send a file's contents as the message\n"
               "  evx app                   open the full-screen chat app\n"
               "  evx login --firefox       export the browser session and verify it\n"
               "  evx export-cookies        write the session as a cookies.txt file\n"
               "  evx export-cookies --browser all\n"
               "                            one cookies.txt per browser, in ~/.config/evx/\n"
               "  evx login --browser cookies\n"
               "                            log in from the exported files, newest first\n"
               "  evx status                check whether the saved session is still alive\n"
               "  evx refresh               renew the saved session once\n"
               "  evx daemon                renew in the background, every 30 minutes",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"evx {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("login", help="export the session and verify the login")
    pl.add_argument("--browser", default="auto",
                    choices=["auto", "firefox", "chrome", "brave", "edge",
                             "chromium", "arc", "cdp", "cookies"],
                    help="which browser to read the session from (default: auto; "
                         "cookies = the exported cookies files, newest first)")
    pl.add_argument("--firefox", action="store_true",
                    help="shorthand for --browser firefox")
    pl.add_argument("--no-open", action="store_true",
                    help="do not open a muse.ai tab to fix a missing session")
    pl.add_argument("--cookie-file", metavar="PATH",
                    help="import cookies from this file instead of a browser")
    pl.add_argument("--cdp-host", metavar="HOST",
                    help="CDP host (default: 127.0.0.1, then the Windows host under WSL)")
    pl.add_argument("--vm-id", metavar="ID",
                    help="use this VM instead of discovering it")
    pl.set_defaults(func=cmd_login)
    psend = sub.add_parser("send", help="send one chat message and print the reply")
    psend.add_argument("text", nargs="?", help="the message to send")
    psend.add_argument("--file", metavar="PATH",
                       help="send the contents of this file instead")
    psend.add_argument("--session-id", metavar="ID",
                       help="send in this side chat instead of the main chat")
    psend.add_argument("--wait", type=int, default=300, metavar="SECONDS",
                       help="seconds to wait for the first reply (default: 300)")
    psend.add_argument("--vm-id", metavar="ID",
                       help="use this VM instead of discovering it")
    psend.set_defaults(func=cmd_send)
    papp = sub.add_parser("app", help="open the full-screen chat app")
    papp.add_argument("--vm-id", metavar="ID",
                      help="use this VM instead of discovering it")
    papp.set_defaults(func=cmd_app)
    psess = sub.add_parser("sessions",
                           help="print the raw chat list (debug)")
    psess.add_argument("--vm-id", metavar="ID",
                       help="use this VM instead of discovering it")
    psess.set_defaults(func=cmd_sessions)
    ps = sub.add_parser("status", help="say whether the saved cookies are still alive")
    ps.set_defaults(func=cmd_status)
    pdoc = sub.add_parser("doctor",
                          help="diagnose the login pipeline and say how to fix it")
    pdoc.set_defaults(func=cmd_doctor)
    pe = sub.add_parser("export-cookies",
                        help="write the browser's muse.ai cookies as a cookies.txt")
    pe.add_argument("--browser", default="auto",
                    choices=["auto", "all", "firefox", "chrome", "brave", "edge",
                             "chromium", "arc", "cdp"],
                    help="which browser to read the session from (default: auto; "
                         "all = one file per browser in ~/.config/evx/)")
    pe.add_argument("--output", "-o", metavar="PATH", default="cookies.txt",
                    help="where to write the file (default: ./cookies.txt; "
                         "ignored with --browser all)")
    pe.add_argument("--output-dir", metavar="DIR",
                    help="directory for --browser all (default: ~/.config/evx/)")
    pe.add_argument("--cdp-host", metavar="HOST",
                    help="CDP host (default: 127.0.0.1, then the Windows host under WSL)")
    pe.set_defaults(func=cmd_export_cookies)
    pr = sub.add_parser("refresh", help="renew the saved session (once)")
    pr.add_argument("--browser", default="auto",
                    choices=["auto", "firefox", "chrome", "brave", "edge",
                             "chromium", "arc", "cdp", "cookies"],
                    help="which browser to re-read (default: auto; "
                         "cookies = the exported cookies files, newest first)")
    pr.add_argument("--cookie-file", metavar="PATH",
                    help="revalidate this file instead of a browser")
    pr.add_argument("--cdp-host", metavar="HOST",
                    help="CDP host (default: 127.0.0.1, then the Windows host under WSL)")
    pr.set_defaults(func=cmd_refresh)
    pk = sub.add_parser("keepalive",
                        help="open muse.ai once to keep the session alive, then renew")
    pk.add_argument("--wait", type=int, default=20, metavar="SECONDS",
                    help="seconds to keep the page open (default: 20)")
    pk.add_argument("--cdp-port", type=int, default=9222, metavar="PORT",
                    help="remote debugging port (default: 9222)")
    pk.add_argument("--cdp-host", metavar="HOST",
                    help="CDP host (default: 127.0.0.1, then the Windows host under WSL)")
    pk.add_argument("--no-notify", action="store_true",
                    help="skip the toast notification")
    pk.set_defaults(func=cmd_keepalive)
    pd = sub.add_parser("daemon", help="renew in the background, in a loop")
    pd.add_argument("--interval", type=int, default=30, metavar="MINUTES",
                    help="minutes between renewals (default: 30)")
    pd.set_defaults(func=cmd_daemon)
    pi = sub.add_parser("install-systemd",
                        help="write the systemd timer (without enabling it)")
    pi.set_defaults(func=cmd_install_systemd)
    pkk = sub.add_parser("install-keepalive",
                         help="write the 3-day keepalive timer (without enabling it)")
    pkk.set_defaults(func=cmd_install_keepalive)
    pc = sub.add_parser("install-cron",
                        help="print the crontab line for keepalive (WSL / no systemd)")
    pc.set_defaults(func=cmd_install_cron)
    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
