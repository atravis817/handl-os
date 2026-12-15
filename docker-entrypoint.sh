#!/bin/sh
# HSEC: a mounted volume is root-owned and shadows the build-time dir.
# Own the data dir at boot, then drop to the non-root app user (uid 1000).
set -e
mkdir -p "${HANDL_DATA_DIR:-/home/handl/.handl}"
chown -R handl:handl "${HANDL_DATA_DIR:-/home/handl/.handl}" 2>/dev/null || true
exec setpriv --reuid=handl --regid=handl --init-groups "$@"
