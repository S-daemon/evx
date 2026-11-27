"""Minimal CLI: `python -m evx login`, `status`, `refresh`, `daemon`.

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


def cmd_login(args):
    """Export the session to ~/.config/evx/cookies.txt and verify the login."""
    if args.firefox:
        try:
            jar, source = read_firefox_cookies()
        except CookieError as e:
            _err(f"could not read Firefox: {e}")
            return 2
        header = jar_to_header(jar)
        # Never overwrite a working file with one that has no session.
        if "hatch_sess=" not in header:
            _err("Firefox has no muse.ai session (hatch_sess)")
            return 2
        save_cookies(header, DEFAULT_COOKIE_FILE)
        _err(f"session saved from {source}")
        cookies = header
    elif args.cookie_file:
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
    else:
        try:
            cookies = load_cookies(DEFAULT_COOKIE_FILE)
        except (CookieError, OSError):
            _err("no saved session; use --firefox or --cookie-file <cookies.txt>")
            return 2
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
    source = "file" if args.cookie_file else "firefox"
    try:
        rep = refresh_session(source=source,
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
    exe = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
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
               "  evx status              check whether the saved session is still alive\n"
               "  evx refresh             renew the saved session once\n"
               "  evx daemon              renew in the background, every 30 minutes",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"evx {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("login", help="export the session and verify the login")
    pl.add_argument("--firefox", action="store_true",
                    help="read the session straight from Firefox")
    pl.add_argument("--cookie-file", metavar="PATH",
                    help="import cookies from this file instead of Firefox")
    pl.add_argument("--vm-id", metavar="ID",
                    help="use this VM instead of discovering it")
    pl.set_defaults(func=cmd_login)
    ps = sub.add_parser("status", help="say whether the saved cookies are still alive")
    ps.set_defaults(func=cmd_status)
    pr = sub.add_parser("refresh", help="renew the saved session (once)")
    pr.add_argument("--cookie-file", metavar="PATH",
                    help="revalidate this file instead of Firefox")
    pr.set_defaults(func=cmd_refresh)
    pd = sub.add_parser("daemon", help="renew in the background, in a loop")
    pd.add_argument("--interval", type=int, default=30, metavar="MINUTES",
                    help="minutes between renewals (default: 30)")
    pd.set_defaults(func=cmd_daemon)
    pi = sub.add_parser("install-systemd",
                        help="write the systemd timer (without enabling it)")
    pi.set_defaults(func=cmd_install_systemd)
    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
