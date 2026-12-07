#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
umask 077
if [ -f config/runtime.env ]; then
    . ./config/runtime.env
fi
export PYTHONPATH="$PWD/src"
platform=$(.venv/bin/python -c 'from studio_voice.runtime import Runtime; print(Runtime.detect().platform)')

download_verified() (
    target=$1
    url=$2
    expected=$3
    if [ -s "$target" ] && [ "$(openssl dgst -sha256 -r "$target" | cut -d ' ' -f 1)" = "$expected" ]; then
        exit 0
    fi
    mkdir -p "$(dirname "$target")"
    file=$(mktemp "$target.XXXXXX")
    trap 'rm -f "$file"' EXIT
    curl -fLsS --retry 3 --retry-all-errors --connect-timeout 15 --max-time 900 "$url" -o "$file"
    if [ "$(openssl dgst -sha256 -r "$file" | cut -d ' ' -f 1)" != "$expected" ]; then
        echo "SHA-256 校验失败：$target" >&2
        exit 1
    fi
    mv "$file" "$target"
)

if [ "$platform" = linux ]; then
    release=https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1
    download_verified models/tts/kokoro-82m-onnx/kokoro-v1.0.onnx "$release/kokoro-v1.0.onnx" \
        beb0d1848dee9a49da392cc3df26958d46cfa35d321edf434f52949153f0df3a
    download_verified models/tts/kokoro-82m-onnx/voices-v1.0.bin "$release/voices-v1.0.bin" \
        bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d
fi

.venv/bin/python scripts/download_models.py --platform "$platform"
download_verified models/vad/silero-vad.onnx \
    https://raw.githubusercontent.com/snakers4/silero-vad/v6.0/src/silero_vad/data/silero_vad.onnx \
    "$(cut -d ' ' -f 1 scripts/silero-vad.sha256)"

if [ "$platform" = linux ]; then
    .venv/bin/python scripts/smoke_models.py --prepare-sample
fi
