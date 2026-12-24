#!/bin/sh
# Run a command with no network but loopback, for the whole process tree it starts (FFmpeg, WebKit
# and every other child included). An unprivileged user namespace is used when the kernel allows
# one; otherwise a root-created namespace whose command is then dropped back to the caller's user.
set -eu
if unshare --net --map-root-user true 2>/dev/null; then
    exec unshare --net --map-root-user sh -c 'ip link set lo up && exec "$@"' isolate "$@"
fi
if sudo -n true 2>/dev/null; then
    exec sudo -n env "PATH=$PATH" --preserve-env unshare --net sh -c \
        'ip link set lo up && uid=$1 && gid=$2 && shift 2 && exec setpriv --reuid="$uid" --regid="$gid" --clear-groups "$@"' \
        isolate "$(id -u)" "$(id -g)" "$@"
fi
echo "cannot create a loopback-only network namespace" >&2
exit 1
