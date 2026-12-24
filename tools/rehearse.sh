#!/bin/sh
# Rehearse a release against a recording stand-in for gh: guards run, nothing is written remotely.
set -eu
root=$(cd "$(dirname "$0")/.." && pwd)
dist=$1
version=$2
log=$(mktemp)
trap 'rm -f "$log"' EXIT
export FAKE_GH_LOG="$log" PATH="$root/tests/standin:$PATH"
release="python3 $root/tools/release.py"
common="--version $version --repo example/lecture-atlas --assets $dist --event workflow_dispatch --ref refs/heads/main"

# shellcheck disable=SC2086
$release preflight $common
# shellcheck disable=SC2086
if $release publish $common 2>/dev/null; then
    echo "publication without an approved digest was not refused" >&2
    exit 1
fi
if grep -Eq '^release (create|edit|upload)' "$log"; then
    echo "a write call reached gh during the rehearsal" >&2
    exit 1
fi
echo "rehearsal ok: guards passed, publication without approval refused, no write calls"
