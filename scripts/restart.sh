#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
if [ -f config/runtime.env ]; then
    . ./config/runtime.env
fi
if ! PYTHONPATH="$PWD/src" .venv/bin/python -c '
from studio_voice.runtime import Runtime
runtime = Runtime.detect()
runtime.check_cuda()
print("重启前检查通过：" + runtime.device)
'; then
    echo "重启前检查未通过，现有服务未停止。" >&2
    exit 1
fi
./scripts/stop.sh
exec ./scripts/start.sh
