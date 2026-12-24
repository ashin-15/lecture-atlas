#!/usr/bin/env python3
"""Print the one-link install command for a reviewed commit of install.py.

The command fetches install.py from one fixed GitHub contents URL at that commit, checks it against
the sha256 printed here, and only then runs it. The sha256 is computed from the commit's own bytes,
so review the commit, then give the command to people through a channel you trust: the digest in
the command, not the network, is what authenticates the installer.
"""

import argparse
import hashlib
import re
import subprocess
import sys
from pathlib import Path

REPO = "ashin-15/lecture-atlas"
TEMPLATE = """( set -eu
d=$(mktemp -d)
trap 'rm -rf -- "$d"' EXIT
cd "$d"
gh auth token --hostname github.com | sed 's/^/Authorization: Bearer /' | curl -qfsS --proto '=https' --max-time 120 -H @- \\
  -H 'Accept: application/vnd.github.raw+json' \\
  'https://api.github.com/repos/{repo}/contents/install.py?ref={commit}' -o install.py
echo '{digest}  install.py' | sha256sum -c -
/usr/bin/python3 -I install.py{args} )"""


def command(root: Path, commit: str, repo: str = REPO, args: str = "") -> str:
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise SystemExit("pass the full 40-character commit id")
    if args and not re.fullmatch(r"( --?[a-z][a-z0-9-]*(=[0-9A-Za-z._-]+)?)+", args):
        raise SystemExit("unsupported installer arguments")
    blob = subprocess.run(["git", "-C", str(root), "show", f"{commit}:install.py"], check=True,
                          capture_output=True).stdout
    return TEMPLATE.format(repo=repo, commit=commit, digest=hashlib.sha256(blob).hexdigest(), args=args)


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
