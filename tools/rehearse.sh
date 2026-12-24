#!/bin/sh
# Rehearse a release against a recording stand-in for gh: guards run, nothing is written remotely.
set -eu
# shellcheck source=tools/env.sh
. "$(dirname "$0")/env.sh"
dist=$1
version=$2
commit=$(git -C "$root" rev-parse HEAD)
log="$work/gh.log"
: > "$log"
# The stand-in answers only what the guards read and records every call.
rehearse() { clean env FAKE_GH_LOG="$log" PATH="$root/tests/standin:$PATH" python3 "$root/tools/release.py" "$@"; }

set -- --version "$version" --repo example/lecture-atlas --assets "$dist" \
    --event workflow_dispatch --ref refs/heads/main --commit "$commit"
rehearse preflight "$@"
if rehearse stage "$@" 2>/dev/null; then
    echo "publication without an approved digest was not refused" >&2
    exit 1
fi
if grep -Eq '^release (create|edit|upload)' "$log"; then
    echo "a write call reached gh during the rehearsal" >&2
    exit 1
fi
echo "rehearsal ok: guards passed, staging without approval refused, no write calls"
