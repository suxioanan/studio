#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
umask 077
mkdir -p run logs
if [ -s run/studio.pid ] && kill -0 "$(cat run/studio.pid)" 2>/dev/null; then
    echo "Studio Voice 已运行" >&2
    exit 1
fi
if lsof -nP -iTCP:"${STUDIO_PORT:-8765}" -sTCP:LISTEN >/dev/null 2>&1; then
    echo "端口已被占用" >&2
    exit 1
fi
touch logs/studio.log logs/bootstrap.log
studio_line=$(awk 'END {print NR + 1}' logs/studio.log)
bootstrap_line=$(awk 'END {print NR + 1}' logs/bootstrap.log)
tail -n "+$studio_line" -F logs/studio.log &
studio_tail=$!
tail -n "+$bootstrap_line" -F logs/bootstrap.log &
bootstrap_tail=$!

stop_log_followers() {
    kill "$studio_tail" "$bootstrap_tail" 2>/dev/null || true
    wait "$studio_tail" "$bootstrap_tail" 2>/dev/null || true
}
trap stop_log_followers EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "正在启动 Studio Voice，等待模型就绪..."
PYTHONUNBUFFERED=1 nohup ./scripts/serve.sh >> logs/bootstrap.log 2>&1 < /dev/null &
pid=$!
echo "$pid" > run/studio.pid
port=${STUDIO_PORT:-8765}
i=0
until curl --noproxy '*' -fsS "http://127.0.0.1:$port/ready" >/dev/null 2>&1; do
    if ! kill -0 "$pid" 2>/dev/null; then
        rm -f run/studio.pid
        echo "Studio Voice 启动失败，请查看 logs/studio.log" >&2
        exit 1
    fi
    i=$((i + 1))
    if [ "$i" -ge 120 ]; then
        echo "模型就绪检查超时，请查看 logs/studio.log" >&2
        exit 1
    fi
    sleep 1
done
sleep 1
echo "Studio Voice 已就绪，PID ${pid}，端口 $port"
