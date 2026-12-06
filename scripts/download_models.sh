#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
umask 077
.venv/bin/python scripts/download_models.py
if shasum -a 256 -c scripts/silero-vad.sha256 >/dev/null 2>&1; then
    exit 0
fi
mkdir -p models/vad
weight=$(mktemp "$PWD/models/vad/.silero.XXXXXX")
trap 'rm -f "$weight"' EXIT HUP INT TERM
curl -fLsS --retry 3 --max-time 300 \
    https://raw.githubusercontent.com/snakers4/silero-vad/v6.0/src/silero_vad/data/silero_vad.onnx \
    -o "$weight"
expected=$(cut -d ' ' -f 1 scripts/silero-vad.sha256)
actual=$(shasum -a 256 "$weight" | cut -d ' ' -f 1)
test "$expected" = "$actual"
mv "$weight" models/vad/silero-vad.onnx
