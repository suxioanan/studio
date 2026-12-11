#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
export HF_HUB_DISABLE_IMPLICIT_TOKEN=1 HF_HUB_DISABLE_TELEMETRY=1 HF_HUB_DOWNLOAD_TIMEOUT=45
unset HF_HUB_OFFLINE
exec .venv/bin/python -c '
from huggingface_hub import snapshot_download
snapshot_download("mlx-community/Qwen3-TTS-12Hz-0.6B-Base-4bit",
    revision="0d6bb6fe33f92d47a507e23b9148940e8366ab5b",
    local_dir="models/tts/qwen3-tts-0.6b-base-4bit",
    allow_patterns=["*.json", "*.safetensors", "merges.txt", "README.md"],
    token=False, max_workers=3)
'
