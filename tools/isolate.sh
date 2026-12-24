#!/bin/sh
# Run a command with no network but loopback, for the whole process tree it starts (FFmpeg, WebKit
# and every other child included), and with only the variables the gate needs. An unprivileged user
# namespace is used when the kernel allows one; otherwise a root-created namespace whose command is
# dropped back to the caller's user before it starts. Root never searches the caller's PATH.
set -eu
trusted=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
tool() {
    PATH=$trusted command -v "$1" || { echo "missing system tool: $1" >&2; exit 1; }
}
env_bin=$(tool env)
unshare_bin=$(tool unshare)
ip_bin=$(tool ip)
sh_bin=$(tool sh)

# The allowlist applies on both paths: no inherited token, account or session variable survives.
set -- "$env_bin" -i PATH="$PATH" LANG=C.UTF-8 \
    ${LA_ISOLATED:+LA_ISOLATED="$LA_ISOLATED"} ${CI:+CI="$CI"} \
    ${CHECK_DIST_DIR:+CHECK_DIST_DIR="$CHECK_DIST_DIR"} \
    ${WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS:+WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS="$WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS"} \
    "$@"

if "$unshare_bin" --net --map-root-user true 2>/dev/null; then
    exec "$unshare_bin" --net --map-root-user "$sh_bin" -c '"$1" link set lo up && shift && exec "$@"' isolate "$ip_bin" "$@"
fi
if sudo -n true 2>/dev/null; then
    setpriv_bin=$(tool setpriv)
    exec sudo -n "$env_bin" -i PATH="$trusted" "$unshare_bin" --net "$sh_bin" -c \
        '"$1" link set lo up && setpriv=$2 && uid=$3 && gid=$4 && shift 4 && exec "$setpriv" --reuid="$uid" --regid="$gid" --clear-groups "$@"' \
        isolate "$ip_bin" "$setpriv_bin" "$(id -u)" "$(id -g)" "$@"
fi
echo "cannot create a loopback-only network namespace" >&2
exit 1
