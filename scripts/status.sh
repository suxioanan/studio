#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
if [ -s run/studio.pid ]; then
    printf 'PID %s\n' "$(cat run/studio.pid)"
fi
lsof -nP -iTCP:"${STUDIO_PORT:-8765}" -sTCP:LISTEN
curl --noproxy '*' -fsS "http://127.0.0.1:${STUDIO_PORT:-8765}/ready"
printf '\n'
