#!/usr/bin/env python3
"""Print the one-line install command for a reviewed commit of install.py.

The command fetches install.py from one fixed GitHub URL at that commit, with no sign-in, and runs it.
Nothing in the command checks the script's content: it is trusted on HTTPS to GitHub and the pinned
commit, so review the commit before giving the command to people.
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

REPO = "ashin-15/lecture-atlas"
# One line with no shell syntax beyond ~ and &&, so it also runs in fish. -f with && keeps a failed or
# cut-off download from running, including an older copy left at the same path.
TEMPLATE = ("curl -qfsSm 120 --create-dirs -o ~/.cache/lecture-atlas-install.py "
            "https://raw.githubusercontent.com/{repo}/{commit}/install.py "
            "&& /usr/bin/python3 -I ~/.cache/lecture-atlas-install.py{args}")


def command(root: Path, commit: str, repo: str = REPO, args: str = "") -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise SystemExit("pass the full 40-character commit id")
    if args and not re.fullmatch(r"( --?[a-z][a-z0-9-]*(=[0-9A-Za-z._-]+)?)+", args):
        raise SystemExit("unsupported installer arguments")
    # A commit without the installer would print a command that can only answer 404.
    if subprocess.run(["git", "-C", str(root), "cat-file", "-e", f"{commit}:install.py"],
                      capture_output=True).returncode:
        raise SystemExit("that commit has no install.py")
    return TEMPLATE.format(repo=repo, commit=commit, args=args)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--repo", default=REPO)
    parser.add_argument("--args", default="", help="extra installer flags, e.g. ' --check'")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    options = parser.parse_args(argv)
    print(command(options.root, options.commit, options.repo, options.args))


if __name__ == "__main__":
    sys.exit(main())
