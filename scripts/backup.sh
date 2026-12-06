#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
umask 077
export PYTHONPATH="$PWD/src"
exec .venv/bin/python scripts/backup.py "$@"
