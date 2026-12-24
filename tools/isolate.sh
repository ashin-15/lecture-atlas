#!/bin/sh
# Run a command with no network but loopback, for the whole process tree it starts (FFmpeg, WebKit
# and every other child included), and with only the variables the gate needs. An unprivileged user
# namespace is used when the kernel allows one; otherwise a root-created namespace whose command is
# dropped back to the caller's user before it starts. Root never searches the caller's PATH.
# The inner sh -c scripts expand their own arguments, so their single quotes are deliberate.
# shellcheck disable=SC2016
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
sudo_bin=$(PATH=$trusted command -v sudo || true)
if [ -n "$sudo_bin" ] && "$sudo_bin" -n true 2>/dev/null; then
    setpriv_bin=$(tool setpriv)
    id_bin=$(tool id)
    uid=$("$id_bin" -u)
    gid=$("$id_bin" -g)
    # A zero or non-numeric identity would leave the test command privileged.
    case $uid:$gid in
        0:* | *:0 | *[!0-9:]* | :* | *:) echo "refusing to run the checks as an invalid or root identity" >&2; exit 1 ;;
    esac
    exec "$sudo_bin" -n "$env_bin" -i PATH="$trusted" "$unshare_bin" --net "$sh_bin" -c \
        '"$1" link set lo up && setpriv=$2 && uid=$3 && gid=$4 && shift 4 && exec "$setpriv" --reuid="$uid" --regid="$gid" --clear-groups "$@"' \
        isolate "$ip_bin" "$setpriv_bin" "$uid" "$gid" "$@"
fi
echo "cannot create a loopback-only network namespace" >&2
exit 1
