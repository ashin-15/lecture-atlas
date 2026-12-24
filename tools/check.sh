#!/bin/sh
# Full local gate. CI runs this same script, so a green local run predicts a green hosted run.
# The whole run, children included, is in a network namespace with loopback only. Inside it,
# everything runs in a clean environment with a disposable HOME, XDG tree and private D-Bus.
set -eu
if [ -z "${LA_ISOLATED:-}" ]; then
    LA_ISOLATED=1 exec sh "$(dirname "$0")/isolate.sh" sh "$0" "$@"
fi
# shellcheck source=tools/env.sh
. "$(dirname "$0")/env.sh"
dist=${CHECK_DIST_DIR:-"$work/dist"}
version=$(release version)
archive=$(release archive-name)

cd "$root"
step "version guard" release check-version
step "workflow policy" release check-workflows
step "python compile" clean python3 -m compileall -q lecture_atlas tools tests install.py
step "javascript syntax" clean node --check lecture_atlas/web/app.js
step "shell syntax" sh -n setup-asr tools/check.sh tools/env.sh tools/isolate.sh tools/launch.sh tools/rehearse.sh
if command -v shellcheck >/dev/null; then
    step "shellcheck" shellcheck -s sh -x setup-asr tools/check.sh tools/env.sh tools/isolate.sh tools/launch.sh tools/rehearse.sh
elif [ -n "${CI:-}" ]; then
    echo "shellcheck is required in CI" >&2
    exit 1
fi
step "system capabilities" gui env PYTHONPATH="$root:$guard" python3 tools/probe_env.py
step "unit tests (all, including Gemma)" gui python3 -m unittest discover -s tests

step "build archive" release build --out "$dist"
step "build again into another folder" release build --out "$work/again"
step "archive is reproducible" cmp "$dist/$archive" "$work/again/$archive"
step "verify assets" release verify-assets --assets "$dist"
step "extracted archive" sh "$root/tools/launch.sh" "$dist"
step "installer journey (install, launch, rerun, uninstall; offline)" gui env PYTHONPATH="$guard" python3 "$root/tools/journey.py" "$dist" "$version"
step "release rehearsal (stand-in gh, nothing published)" sh "$root/tools/rehearse.sh" "$dist" "$version"
printf '\nAll checks passed.\n'
