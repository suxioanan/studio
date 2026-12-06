#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
[ -s run/studio.pid ] || { echo "Studio Voice 未运行"; exit 0; }
pid=$(cat run/studio.pid)
command=$(ps -p "$pid" -o command= 2>/dev/null || true)
case "$command" in
    *" -m uvicorn studio_voice.main:app "*) kill -TERM "$pid" ;;
    '') ;;
    *) echo "PID 对应其他进程，停止操作已中止" >&2; exit 1 ;;
esac
i=0
while kill -0 "$pid" 2>/dev/null; do
    i=$((i + 1))
    [ "$i" -lt 60 ] || { echo "等待服务停止超时" >&2; exit 1; }
    sleep 1
done
rm -f run/studio.pid
echo "Studio Voice 已停止"
