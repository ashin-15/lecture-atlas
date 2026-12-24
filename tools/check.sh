#!/bin/sh
# Full local gate. CI runs this same script, so a green local run predicts a green hosted run.
# Everything runs in a disposable HOME and XDG tree with no tokens and no network use.
set -eu
root=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -m 700 "$work/home" "$work/data" "$work/config" "$work/cache" "$work/state" "$work/run"
export HOME="$work/home" XDG_DATA_HOME="$work/data" XDG_CONFIG_HOME="$work/config"
export XDG_CACHE_HOME="$work/cache" XDG_STATE_HOME="$work/state" XDG_RUNTIME_DIR="$work/run"
export PYTHONPYCACHEPREFIX="$work/pycache" PYTHONDONTWRITEBYTECODE=1
unset GH_TOKEN GITHUB_TOKEN OPENAI_API_KEY ANTHROPIC_API_KEY HF_TOKEN
dist=${CHECK_DIST_DIR:-"$work/dist"}
tool="python3 $root/tools/release.py"

step() { printf '\n== %s\n' "$1"; shift; "$@"; }
gui() { xvfb-run -a dbus-run-session -- "$@"; }

cd "$root"
step "version guard" $tool check-version
step "workflow policy" $tool check-workflows
step "python compile" python3 -m compileall -q lecture_atlas tools tests
step "javascript syntax" node --check lecture_atlas/web/app.js
step "shell syntax" sh -n setup-asr tools/check.sh
if command -v shellcheck >/dev/null; then
    step "shellcheck" shellcheck -s sh setup-asr tools/check.sh
elif [ -n "${CI:-}" ]; then
    echo "shellcheck is required in CI" >&2
    exit 1
fi
step "system capabilities" gui env PYTHONPATH="$root" python3 tools/probe_env.py
step "unit tests (all, including Gemma)" gui python3 -m unittest discover -s tests

step "build archive" $tool build --out "$dist"
step "archive is reproducible" sh -c "$tool build --out '$work/again' >/dev/null && cmp '$dist/lecture-atlas-$(python3 -c 'import lecture_atlas as a;print(a.__version__)').tar.gz' '$work/again/lecture-atlas-$(python3 -c 'import lecture_atlas as a;print(a.__version__)').tar.gz'"
step "verify assets" $tool verify-assets --assets "$dist"
tree=$($tool extract --assets "$dist" --dest "$work/extracted")
version=$(python3 -c 'import lecture_atlas as a;print(a.__version__)')
step "extracted tree capabilities" gui env PYTHONPATH="$tree" python3 "$root/tools/probe_env.py"
step "extracted desktop launch" gui timeout 90 python3 "$root/tools/smoke_launch.py" "$tree" "$version"

step "release rehearsal (stand-in gh, nothing published)" sh "$root/tools/rehearse.sh" "$dist" "$version"
printf '\nAll checks passed.\n'
