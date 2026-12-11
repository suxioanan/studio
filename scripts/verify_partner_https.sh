#!/bin/sh
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export PYTHONDONTWRITEBYTECODE=1
exec "$root/.venv/bin/python" -u "$root/scripts/verify_partner_https.py" "$@"
