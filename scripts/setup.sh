#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
umask 077
test "$(uname -m)" = arm64
mkdir -p cache/uv cache/npm data/samples
UV_CACHE_DIR="$PWD/cache/uv" uv sync --locked --python 3.12
if [ ! -s data/samples/zh-smoke.wav ]; then
    sample_dir=$(mktemp -d "$PWD/data/samples/.smoke.XXXXXX")
    trap 'rm -rf "$sample_dir"' EXIT HUP INT TERM
    say -v Tingting -o "$sample_dir/input.aiff" '你好，欢迎使用语音服务。'
    ffmpeg -nostdin -v error -i "$sample_dir/input.aiff" -ar 16000 -ac 1 "$sample_dir/sample.wav"
    mv "$sample_dir/sample.wav" data/samples/zh-smoke.wav
fi
