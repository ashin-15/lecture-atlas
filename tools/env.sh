# shellcheck shell=sh
# Sourced by the check scripts. Provides a disposable home and credential store, a clean
# environment that carries no inherited accounts or tokens, and a loopback-only Python guard.
root=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -m 700 "$work/home" "$work/data" "$work/config" "$work/cache" "$work/state" "$work/run"
guard="$root/tools/netguard"

# Runs a command with only the variables listed here; nothing else is inherited.
clean() {
    env -i PATH="$PATH" LANG=C.UTF-8 HOME="$work/home" XDG_DATA_HOME="$work/data" \
        XDG_CONFIG_HOME="$work/config" XDG_CACHE_HOME="$work/cache" XDG_STATE_HOME="$work/state" \
        XDG_RUNTIME_DIR="$work/run" PYTHONPYCACHEPREFIX="$work/pycache" PYTHONDONTWRITEBYTECODE=1 \
        PYTHONPATH="$guard" ${CI:+CI="$CI"} \
        ${WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS:+WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS="$WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS"} \
        "$@"
}
# A private session bus keeps every keyring and account service of the real login out of reach.
gui() { clean python3 "$root/tools/reap.py" xvfb-run -a dbus-run-session -- "$@"; }
release() { clean python3 "$root/tools/release.py" "$@"; }
step() { printf '\n== %s\n' "$1"; shift; "$@"; }
