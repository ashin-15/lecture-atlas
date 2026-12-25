#!/usr/bin/env python3
"""Clean-distribution installer journeys in disposable containers (needs docker and network for packages).

Usage: distro_journey.py ubuntu|cachyos ASSETS_DIR VERSION

1. A fresh image gets only an ordinary user with sudo, Python, Xvfb and FFmpeg (test scaffolding).
2. Missing desktop packages: --check lists the exact command and changes nothing; with no terminal it
   stops; declining changes nothing; confirming runs only the fixed package command.
3. The container is snapshotted and re-run with NO network: the installer installs the release from the
   loopback stand-in for GitHub with no GitHub CLI installed, the launcher starts the app, a window
   shows the bundled lectures, a rerun is a no-op and uninstall keeps the library.
Everything it creates (containers, the snapshot image) is removed at the end.
"""

import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGES = {"ubuntu": "ubuntu:24.04", "cachyos": "cachyos/cachyos:latest"}
PREP = {
    "ubuntu": "apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "
              "sudo python3 xvfb xauth dbus ffmpeg bsdutils ca-certificates >/dev/null",
    "cachyos": "pacman -Syu --noconfirm --needed sudo python xorg-server-xvfb xorg-xauth dbus ffmpeg util-linux "
               ">/dev/null 2>&1",
}
USER = ("useradd -m tester && echo 'tester ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/tester && "
        "chmod 440 /etc/sudoers.d/tester")
ENVIRONMENT = ["-e", "PYTHONDONTWRITEBYTECODE=1", "-e", "WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS=1",
               "-e", "LANG=C.UTF-8"]


def docker(*args, check=True):
    print("$ docker", " ".join(args[:6]), "...", flush=True)
    return subprocess.run(["docker", *args], check=check, text=True, capture_output=True)


def expect(condition, message, detail=""):
    print(("ok   " if condition else "FAIL ") + message, flush=True)
    if not condition:
        print(detail)
        raise SystemExit(1)


def main():
    flavor, assets, version = sys.argv[1], Path(sys.argv[2]).resolve(), sys.argv[3]
    name = f"la-{flavor}-{uuid.uuid4().hex[:8]}"
    snapshot = f"{name}-deps"
    mounts = ["-v", f"{ROOT}:/src:ro", "-v", f"{assets}:/assets:ro"]
    try:
        docker("run", "-d", "--name", name, *ENVIRONMENT, *mounts, IMAGES[flavor], "sleep", "infinity")
        prepared = docker("exec", name, "sh", "-c", f"{PREP[flavor]} && {USER} && head -3 /etc/os-release")
        print(prepared.stdout)
        as_user = "su tester -c "
        # The installer asks once; the package manager then shows its transaction and asks itself (apt and
        # pacman both default to yes on an empty line, and pacman may offer provider choices). Later
        # answers are spaced out because sudo and the managers discard input typed ahead.
        pty = ("(printf '%s\\n' {answer}; for i in 1 2 3 4 5 6; do sleep 8; printf '\\n'; done) | "
               "script -qec 'python3 -I /src/install.py' /dev/null")

        def step(script):
            # A closed proxy port: these steps never reach the real GitHub. The package manager runs with
            # its own clean environment, so it still reaches its mirrors.
            r = docker("exec", name, "sh", "-c", f"cd /home/tester && {as_user}\"export HTTPS_PROXY=http://127.0.0.1:9; {script}\"",
                       check=False)
            return r.returncode, r.stdout + r.stderr

        # -- the container must start without the desktop packages
        code, _ = step("command -v gh")
        expect(code != 0, "clean image has no GitHub CLI")
        probe = "python3 -c 'import gi'"
        code, _ = step(probe)
        expect(code != 0, "clean image has no PyGObject")
        code, out = step("python3 -I /src/install.py --check")
        expect(code == 2 and "Run as an administrator:  sudo" in out and "Check only" in out,
               "check mode lists the exact package command and stops", out)
        print(out)
        code, _ = step(probe)
        expect(code != 0, "check changed nothing")
        code, out = step("python3 -I /src/install.py < /dev/null")
        expect(code == 2 and "No terminal to confirm on" in out, "no terminal: stops with instructions", out)
        code, out = step(pty.format(answer="n"))
        expect("Declined; nothing was changed." in out, "declining changes nothing", out)
        code, _ = step(probe)
        expect(code != 0, "still no PyGObject after declining")
        code, out = step(pty.format(answer="y"))
        print(out)
        expect("Missing system requirements" in out and "Run that command now" in out, "confirmation was asked", out)
        code, out = step("python3 -I /src/install.py --check")
        expect("Missing system requirements" not in out, "after confirming, every requirement is present", out)

        # -- snapshot and go offline
        docker("commit", name, snapshot)
        docker("rm", "-f", name)
        journey = (f"cd /home/tester && su tester -c 'cd /tmp && xvfb-run -a dbus-run-session -- "
                   f"python3 /src/tools/journey.py /assets {version}'")
        result = docker("run", "--rm", "--network", "none", *ENVIRONMENT, *mounts, snapshot, "sh", "-c", journey,
                        check=False)
        print(result.stdout, result.stderr)
        expect(result.returncode == 0, f"offline install, launch, rerun and uninstall on {flavor}",
               result.stdout + result.stderr)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        subprocess.run(["docker", "rmi", "-f", snapshot], capture_output=True)


if __name__ == "__main__":
    main()
