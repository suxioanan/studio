#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
umask 077
if [ -f config/runtime.env ]; then
    . ./config/runtime.env
fi
case "$(uname -s)" in
    Darwin|Linux) ;;
    *) echo "Studio Voice 支持 macOS 和 Linux" >&2; exit 1 ;;
esac
mkdir -p cache/uv cache/npm data/samples
if [ -n "${STUDIO_SPEAKER_MODEL:-}" ]; then
    UV_CACHE_DIR="$PWD/cache/uv" uv sync --locked --python 3.12 --extra speaker
else
    UV_CACHE_DIR="$PWD/cache/uv" uv sync --locked --python 3.12
fi
PYTHONPATH="$PWD/src" .venv/bin/python -m studio_voice.runtime
if [ "$(uname -s)" = Darwin ] && ! PYTHONPATH="$PWD/src" .venv/bin/python -c '
from pathlib import Path
from studio_voice.sample import read_smoke_sample
raise SystemExit(read_smoke_sample(Path("data/samples/zh-smoke.wav")) is None)
'; then
    sample_dir=$(mktemp -d "$PWD/data/samples/.smoke.XXXXXX")
    trap 'rm -rf "$sample_dir"' EXIT HUP INT TERM
    say -v Tingting -o "$sample_dir/input.aiff" '你好，欢迎使用语音服务。'
    ffmpeg -nostdin -v error -i "$sample_dir/input.aiff" -ar 16000 -ac 1 "$sample_dir/sample.wav"
    mv "$sample_dir/sample.wav" data/samples/zh-smoke.wav
fi
