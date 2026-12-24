#!/bin/sh
# Extract a release archive from an assets folder and launch it as a real window, with a
# disposable home, no credentials and a network namespace holding only loopback.
set -eu
if [ -z "${LA_ISOLATED:-}" ]; then
    LA_ISOLATED=1 exec sh "$(dirname "$0")/isolate.sh" sh "$0" "$@"
fi
# shellcheck source=tools/env.sh
. "$(dirname "$0")/env.sh"
assets=$1
version=$(release version)
tree=$(release extract --assets "$assets" --dest "$work/extracted")
step "extracted tree capabilities" gui env PYTHONPATH="$tree:$guard" python3 "$root/tools/probe_env.py"
step "extracted desktop launch" gui timeout 90 env PYTHONPATH="$guard" python3 "$root/tools/smoke_launch.py" "$tree" "$version"
