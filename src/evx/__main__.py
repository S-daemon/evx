"""Minimal CLI: `python -m evx login`, `status`, `refresh`, `daemon`,
`export-cookies`.

Never prints cookies or tokens. It only says whether the login works
and which VM you got. JSON on stdout, errors on stderr.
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


def cmd_login(args):
    """Export the session to ~/.config/evx/cookies.txt and verify the login.

    --browser auto tries the browsers first, then the exported cookies
    files (newest first). --browser cookies tries only the files.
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
    candidates = []
    try:
        cookies, source = _header_from_browser(args.browser, args.cdp_host)
        candidates.append((cookies, source))
    except CookieError as e:
        if args.browser != "auto":
            _err(f"could not read the browser session: {e}")
            return 2
        _err(f"no browser session ({e}); trying exported cookies files")
    if args.browser == "auto":
        candidates.extend(_file_candidates())
    last_err = None
    for cookies, source in candidates:
        if "hatch_sess=" not in cookies:
            continue
        try:
            sess = login(cookies, vm_id=args.vm_id)
        except AuthError as e:
            last_err = e
            continue
        except VMUnavailable as e:
            _err(str(e))
            return 3
        save_cookies(cookies, DEFAULT_COOKIE_FILE)
        _err(f"session saved from {source}")
        _out({"ok": True, "vm_id": sess.vm_id})
        return 0
    _err("no working session found"
         + (f": {last_err}" if last_err else ""))
    return 2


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
               "  evx login --firefox     export the browser session and verify it\n"
               "  evx export-cookies      write the session as a cookies.txt file\n"
               "  evx export-cookies --browser all\n"
               "                          one cookies.txt per browser, in ~/.config/evx/\n"
               "  evx login --browser cookies\n"
               "                          log in from the exported files, newest first\n"
               "  evx status              check whether the saved session is still alive\n"
               "  evx refresh             renew the saved session once\n"
               "  evx daemon              renew in the background, every 30 minutes",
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
    pl.add_argument("--cookie-file", metavar="PATH",
                    help="import cookies from this file instead of a browser")
    pl.add_argument("--cdp-host", metavar="HOST",
                    help="CDP host (default: 127.0.0.1, then the Windows host under WSL)")
    pl.add_argument("--vm-id", metavar="ID",
                    help="use this VM instead of discovering it")
    pl.set_defaults(func=cmd_login)
    ps = sub.add_parser("status", help="say whether the saved cookies are still alive")
    ps.set_defaults(func=cmd_status)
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
