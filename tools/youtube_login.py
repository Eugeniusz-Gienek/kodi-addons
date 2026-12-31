#!/usr/bin/env python3
# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""Signs in to YouTube for the yt-dlp add-on on a Kodi box, so saved videos get YouTube Premium's better sound

  python3 youtube_login.py root@KODI        signs in and puts the login on the box, over ssh
  python3 youtube_login.py                  signs in and leaves the login here as youtube-cookies.txt, to be copied by
                                            hand into userdata/addon_data/script.module.ytcast.ytdlp/ in Kodi's folder

It opens a Firefox of its own (a new, empty profile; yours isn't touched). Sign in to YouTube there and close it. Only
YouTube's cookies are taken from it, they go straight to the box and are never shown, and the profile is deleted. So the
box has a login of its own, which your browser doesn't renew behind its back, and which you can end any time in your
Google account (Security > Your devices).

That login is as good as a password. YouTube may block accounts used outside its own apps; the risk is yours.
Needs Python 3.8+ and Firefox, and ssh for the first form."""

import argparse
import contextlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile

FOLDER = "$HOME/.kodi/userdata/addon_data/script.module.ytcast.ytdlp"
NAME = "youtube-cookies.txt"
LOGIN = ("LOGIN_INFO",), ("SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID")
START = "https://accounts.google.com/ServiceLogin?service=youtube&continue=https%3A%2F%2Fwww.youtube.com%2F"
PLACES = ("/Applications/Firefox.app/Contents/MacOS/firefox", r"C:\Program Files\Mozilla Firefox\firefox.exe",
          r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe")


def find_firefox(given=None):
    for name in [given] if given else ["firefox", "firefox-bin", "firefox-esr"] + list(PLACES):
        found = shutil.which(name)
        if found:
            return found
    return None


def cookies_of(profile):
    """YouTube's cookies in a (closed) Firefox profile, as yt-dlp reads them; None without a login among them"""
    path = os.path.join(profile, "cookies.sqlite")
    if not os.path.exists(path):
        return None
    with contextlib.closing(sqlite3.connect(path)) as db:
        # Since Firefox 142 (version 16) the time is in milliseconds
        per_second = 1000 if db.execute("PRAGMA user_version").fetchone()[0] >= 16 else 1
        rows = db.execute("SELECT host, path, isSecure, expiry, name, value FROM moz_cookies "
                          "WHERE host = 'youtube.com' OR host LIKE '%.youtube.com'").fetchall()
    names = {row[4] for row in rows}
    if not all(names & set(some) for some in LOGIN):
        return None
    lines = ["# Netscape HTTP Cookie File"]
    for host, where, secure, expiry, name, value in rows:
        lines.append("\t".join((host, "TRUE" if host.startswith(".") else "FALSE", where, "TRUE" if secure else "FALSE",
                                str(int(expiry or 0) // per_second), name, value)))
    return "\n".join(lines) + "\n"


def to_box(target, folder, text):
    """Over ssh's input, so it's on no command line and in no file on the way; readable for its owner only"""
    script = ('umask 077; d="%s"; [ -d "${d%%/addon_data/*}" ] || { echo "no Kodi folder there: $d" >&2; exit 3; }; '
              'mkdir -p "$d" && cat > "$d/%s.new" && mv "$d/%s.new" "$d/%s"' % (folder, NAME, NAME, NAME))
    return subprocess.run(["ssh", target, script], input=text.encode()).returncode


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("box", nargs="?", help="user@host of the Kodi box (LibreELEC: root@...)")
    p.add_argument("--folder", default=FOLDER, help="the add-on's data folder there (default: %(default)s)")
    p.add_argument("--firefox", help="which Firefox to start")
    args = p.parse_args(argv)
    if args.box and args.box.startswith("-") or '"' in args.folder:
        p.error("that's not a box, or not a folder")
    firefox = find_firefox(args.firefox)
    if not firefox:
        print("This needs Firefox: https://www.mozilla.org/firefox/ (or say where it is with --firefox).", file=sys.stderr)
        return 2
    if args.box and not shutil.which("ssh"):
        print("This needs ssh to reach %s. Without a box it leaves the file here, for copying by hand." % args.box, file=sys.stderr)
        return 2
    profile = tempfile.mkdtemp(prefix="youtube-login-")  # only its owner can look into it
    try:
        with open(os.path.join(profile, "user.js"), "w") as f:  # straight to the point
            f.write('user_pref("browser.aboutwelcome.enabled", false);\nuser_pref("datareporting.policy.dataSubmissionEnabled",'
                    ' false);\nuser_pref("browser.shell.checkDefaultBrowser", false);\n'
                    'user_pref("signon.rememberSignons", false);\nuser_pref("trailhead.firstrun.didSeeAboutWelcome", true);\n')
        print("Firefox opens. Sign in to YouTube there with your Premium account, wait until YouTube shows, then close "
              "that window.")
        subprocess.run([firefox, "--no-remote", "--new-instance", "--profile", profile, START],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        text = cookies_of(profile)
        if not text:
            print("There's no YouTube login in it yet. Please run this again, and close Firefox only once you see YouTube, "
                  "signed in.", file=sys.stderr)
            return 1
        if args.box:
            if to_box(args.box, args.folder, text):
                print("It didn't get to %s. Nothing was left behind; run this again once ssh works." % args.box, file=sys.stderr)
                return 1
            print("Done: the login is on %s. The next saved video gets the better sound." % args.box)
        else:
            with os.fdopen(os.open(NAME, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                f.write(text)
            print("Done: %s. Move it to the box, it's as good as a password." % os.path.abspath(NAME))
        return 0
    finally:
        shutil.rmtree(profile, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
