#!/bin/sh
set -eu

if [ "$(id -u)" -eq 0 ]; then
    echo "tv-renamer: refusing to run as root; set a nonroot user in the image or Compose" >&2
    exit 1
fi

STATE_DIR="${STATE_DIR:-/state}"

if [ ! -d "$STATE_DIR" ]; then
    echo "tv-renamer: state directory $STATE_DIR does not exist" >&2
    exit 1
fi

if [ ! -w "$STATE_DIR" ]; then
    echo "tv-renamer: state directory $STATE_DIR is not writable by uid $(id -u)" >&2
    exit 1
fi

umask "${UMASK:-002}"

exec "$@"
