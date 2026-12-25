#!/usr/bin/env python3
"""Install a built release archive with the real installer, launch it and remove it, all offline.

Usage: journey.py ASSETS_DIR VERSION [--keep-home DIR]. Needs a display (Xvfb) and openssl. GitHub is
the loopback HTTPS stand-in from tests/standin, serving ASSETS_DIR as if it were an immutable release,
and the installer finds no GitHub CLI, so no network, account or model is involved. Used by the gate
and on clean distribution images.
"""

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
sys.path.insert(0, str(ROOT / "tests/standin"))

from github_https import GitHub  # noqa: E402


def serve(fixture: Path, assets: Path, version: str):
    tag = f"v{version}"
    (fixture / "assets" / tag).mkdir(parents=True)
    listing = []
    for path in sorted(assets.iterdir()):
        shutil.copy(path, fixture / "assets" / tag / path.name)
        listing.append({"name": path.name, "size": path.stat().st_size})
    manifest = json.loads((assets / "MANIFEST.json").read_text())
    (fixture / "releases.json").write_text(json.dumps({tag: {"tag_name": tag, "draft": False, "prerelease": False,
                                                             "immutable": True, "assets": listing}}))
    (fixture / "refs.json").write_text(json.dumps({tag: manifest["commit"]}))


def check(condition, message):
    print(("ok   " if condition else "FAIL ") + message, flush=True)
    if not condition:
        sys.exit(1)


def main():
    assets, version = Path(sys.argv[1]).resolve(), sys.argv[2]
    work = Path(tempfile.mkdtemp(prefix="journey-"))
    github = GitHub(work / "github")
    try:
        home, fixture, bindir = work / "home", work / "github", work / "bin"
        for folder in (home, fixture, bindir):
            folder.mkdir()
        serve(fixture, assets, version)
        github.__enter__()
        env = {k: v for k, v in os.environ.items() if k in ("DISPLAY", "DBUS_SESSION_BUS_ADDRESS", "XAUTHORITY",
                                                           "WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", "LANG")}
        env.update(PATH=os.environ["PATH"], HOME=str(home), XDG_DATA_HOME=str(home / ".local/share"),
                   XDG_CACHE_HOME=str(home / ".cache"), XDG_CONFIG_HOME=str(home / ".config"),
                   XDG_RUNTIME_DIR=str(work / "run"))
        (work / "run").mkdir(mode=0o700)

        def installer(*args):
            # An empty PATH folder: there is no GitHub CLI to sign in with.
            return subprocess.run([sys.executable, "-I", str(ROOT / "install.py"), *args],
                                  env={**env, **github.env(), "PATH": str(bindir)},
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
        check(github.requests and not any("authorization" in r[2] for r in github.requests),
              "the installer downloaded from the stand-in without any sign-in")
    finally:
        if github.requests:
            github.__exit__()
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
