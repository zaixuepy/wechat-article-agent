#!/usr/bin/env bash
# 一条命令启动「公众号写作 Agent」本地控制台。
#
#   bash scripts/launch.sh              # 用默认端口 8787、默认数据目录
#   WAA_PORT=9000 bash scripts/launch.sh
#   WAA_DATA_DIR=~/my-topics bash scripts/launch.sh
#   WAA_NO_OPEN=1 bash scripts/launch.sh   # 不自动开浏览器
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "$HERE/../app" && pwd)"
PY="${PYTHON:-python3}"
PORT="${WAA_PORT:-8787}"
DATA_DIR="${WAA_DATA_DIR:-$HOME/.wechat-article-agent}"

if ! command -v "$PY" >/dev/null 2>&1; then
  echo "找不到 python3。本应用只用 Python 标准库，装个 Python 3.8+ 即可。" >&2
  exit 1
fi

mkdir -p "$DATA_DIR"

if [ "${WAA_NO_OPEN:-0}" != "1" ]; then
  (
    for _ in $(seq 1 40); do
      sleep 0.25
      if curl -fsS "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
        if command -v open >/dev/null 2>&1; then open "http://127.0.0.1:${PORT}/"
        elif command -v xdg-open >/dev/null 2>&1; then xdg-open "http://127.0.0.1:${PORT}/"
        fi
        break
      fi
    done
  ) &
fi

exec "$PY" "$APP_DIR/server.py" --port "$PORT" --data-dir "$DATA_DIR"
