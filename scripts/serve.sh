#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
umask 077
if [ -f config/runtime.env ]; then
    . ./config/runtime.env
fi
mkdir -p run logs
if [ ! -s run/setup-token ]; then
    openssl rand -hex 24 > run/setup-token
fi
export STUDIO_SETUP_TOKEN="$(cat run/setup-token)"
export HF_HOME="$PWD/cache/huggingface"
export HF_HUB_OFFLINE=1
if [ -f config/llm.local.env ]; then
    . ./config/llm.local.env
fi
. ./config/llm.env

export PYTHONPATH="$PWD/src"
.venv/bin/python -m studio_voice.runtime
exec .venv/bin/python -m uvicorn studio_voice.main:app \
    --proxy-headers --forwarded-allow-ips 127.0.0.1 \
    --host "${STUDIO_HOST:-0.0.0.0}" --port "${STUDIO_PORT:-8765}" --workers 1 --ws-max-size 4096 --ws-max-queue 8 --log-config config/logging.json
