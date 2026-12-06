#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
. ./config/llm.env

if ! command -v ollama >/dev/null 2>&1; then
    echo "请先安装并启动用于本地部署的 Ollama。" >&2
    exit 1
fi

model=${1:-$LLM_MODEL}
if [ -z "$model" ]; then
    echo "请指定 Ollama 模型名。" >&2
    exit 1
fi

exec ollama pull "$model"
