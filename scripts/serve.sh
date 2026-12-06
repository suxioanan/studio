#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
umask 077
mkdir -p run logs
if [ ! -s run/setup-token ]; then
    openssl rand -hex 24 > run/setup-token
fi
export STUDIO_SETUP_TOKEN="$(cat run/setup-token)"
export HF_HOME="$PWD/cache/huggingface"
export HF_HUB_OFFLINE=1
. ./config/llm.env

export PYTHONPATH="$PWD/src"
exec .venv/bin/python -m uvicorn studio_voice.main:app \
    --host "${STUDIO_HOST:-0.0.0.0}" --port "${STUDIO_PORT:-8765}" --workers 1 --ws-max-size 4096 --ws-max-queue 8 --log-config config/logging.json
