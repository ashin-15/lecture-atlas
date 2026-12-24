#!/bin/sh
# Extract a release archive from an assets folder and launch it as a real window, with a
# disposable home, no credentials and loopback-only networking in Python.
set -eu
# shellcheck source=tools/env.sh
. "$(dirname "$0")/env.sh"
assets=$1
version=$(cd "$root" && python3 -c 'import lecture_atlas as a;print(a.__version__)')
tree=$(release extract --assets "$assets" --dest "$work/extracted")
step "extracted tree capabilities" gui env PYTHONPATH="$tree:$guard" python3 "$root/tools/probe_env.py"
step "extracted desktop launch" gui timeout 90 env PYTHONPATH="$guard" python3 "$root/tools/smoke_launch.py" "$tree" "$version"
