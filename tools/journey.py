#!/usr/bin/env python3
"""Install a built release archive with the real installer, launch it and remove it, all offline.

Usage: journey.py ASSETS_DIR VERSION [--keep-home DIR]. Needs a display (Xvfb). The GitHub CLI is the
recording stand-in from tests/standin, serving ASSETS_DIR as if it were a signed, immutable release,
so no network, account or model is involved. Used by the gate and on clean distribution images.
"""

import hashlib
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def serve(gh: Path, assets: Path, version: str):
    tag = f"v{version}"
    (gh / "assets" / tag).mkdir(parents=True)
    listing, signed = [], {}
    for path in sorted(assets.iterdir()):
        shutil.copy(path, gh / "assets" / tag / path.name)
        listing.append({"name": path.name, "size": path.stat().st_size})
        signed[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    manifest = json.loads((assets / "MANIFEST.json").read_text())
    (gh / "releases.json").write_text(json.dumps({tag: {"tag_name": tag, "draft": False, "prerelease": False,
                                                        "immutable": True, "assets": listing}}))
    (gh / "refs.json").write_text(json.dumps({tag: manifest["commit"]}))
    (gh / "signed.json").write_text(json.dumps({tag: signed}))
    (gh / "unverified.txt").write_text("")
    (gh / "calls.log").write_text("")


def check(condition, message):
    print(("ok   " if condition else "FAIL ") + message, flush=True)
    if not condition:
        sys.exit(1)


def main():
    assets, version = Path(sys.argv[1]).resolve(), sys.argv[2]
    work = Path(tempfile.mkdtemp(prefix="journey-"))
    try:
        home, gh, bindir = work / "home", work / "gh", work / "bin"
        for folder in (home, gh, bindir):
            folder.mkdir()
        serve(gh, assets, version)
        (bindir / "gh").write_text(f'#!/bin/sh\nFAKE_GH="{gh}" exec "{ROOT / "tests/standin/gh_installer"}" "$@"\n')
        (bindir / "gh").chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k in ("DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "XAUTHORITY",
                                                           "WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", "LANG")}
        env.update(PATH=f"{bindir}:{os.environ['PATH']}", HOME=str(home), XDG_DATA_HOME=str(home / ".local/share"),
                   XDG_CACHE_HOME=str(home / ".cache"), XDG_CONFIG_HOME=str(home / ".config"),
                   XDG_RUNTIME_DIR=str(work / "run"))
        (work / "run").mkdir(mode=0o700)

        def installer(*args):
            return subprocess.run([sys.executable, "-I", str(ROOT / "install.py"), *args], env=env,
                                  capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=600)

        result = installer()
        print(result.stdout + result.stderr)
        check(result.returncode == 0, "installer finished from the stand-in release")
        launcher = home / ".local/bin/lecture-atlas"
        entry = home / ".local/share/applications/lecture-atlas.desktop"
        check(launcher.is_file() and entry.is_file(), "launcher and desktop entry exist")
        exec_line = [l for l in entry.read_text().splitlines() if l.startswith("Exec=")][0]
        check(exec_line == f'Exec="{launcher}"', "desktop entry runs the absolute launcher")

        # The desktop entry's command, started the way a menu does: no terminal, nothing inherited.
        process = subprocess.Popen([str(launcher)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   stdin=subprocess.DEVNULL, text=True, start_new_session=True)
        library = home / ".local/share/lecture-atlas/library.sqlite3"
        deadline = time.time() + 60
        while time.time() < deadline and process.poll() is None:
            if library.exists():
                try:
                    with sqlite3.connect(f"file:{library}?mode=ro", uri=True) as db:
                        if db.execute("SELECT count(*) FROM lectures").fetchone()[0] >= 2:
                            break
                except sqlite3.Error:
                    pass
            time.sleep(0.5)
        time.sleep(3)
        alive = process.poll() is None
        os.killpg(process.pid, signal.SIGTERM) if alive else None
        out, err = process.communicate(timeout=30)
        check(alive, "launcher keeps the app running (" + (err.strip().splitlines() or ["no error"])[-1] + ")")
        check("Traceback" not in err, "no error was printed at start-up")
        with sqlite3.connect(f"file:{library}?mode=ro", uri=True) as db:
            check(db.execute("SELECT count(*) FROM lectures WHERE sample = 1").fetchone()[0] >= 2,
                  "both bundled lectures are in the library")

        # The installed code itself, in a real window, from the installed tree.
        tree = home / ".local/opt/lecture-atlas/current"
        window = subprocess.run([sys.executable, str(ROOT / "tools/smoke_launch.py"), str(tree.resolve()), version],
                                env={**env, "PYTHONPATH": str(tree)}, capture_output=True, text=True, timeout=120)
        print(window.stdout + window.stderr)
        check(window.returncode == 0, "installed tree opens a window that shows the bundled lectures")

        # A student's session on the installed copy: import text and replay, close, reopen.
        for phase in ("first", "again"):
            use = subprocess.run([sys.executable, str(ROOT / "tools/installed_use.py"), str(tree.resolve()), phase],
                                 env={**env, "PYTHONPATH": str(tree)}, capture_output=True, text=True, timeout=180)
            print(use.stdout + use.stderr)
            check(use.returncode == 0, f"installed copy: {'import, search and replay' if phase == 'first' else 'reopen keeps the data'}")

        again = installer()
        check(again.returncode == 0 and "already installed" in again.stdout, "running the installer again is a no-op")
        removed = installer("--uninstall")
        check(removed.returncode == 0 and not (home / ".local/opt/lecture-atlas").exists()
              and not launcher.exists() and not entry.exists(), "uninstall removes the app")
        check(library.exists(), "uninstall keeps the library")
        calls = (gh / "calls.log").read_text()
        check("token_in_env=True" not in calls, "no credential reached the stand-in gh")
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
