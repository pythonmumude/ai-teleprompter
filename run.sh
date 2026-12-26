#!/usr/bin/env bash
# 启动提词器（云端 ASR 版）。
#
# 用法：
#   ./run.sh                      正常启动（连接阿里云 Fun-ASR-Realtime）
#   ./run.sh --dry                只起网页，不连接云端 ASR（调界面用）
#   ./run.sh --script 稿子.txt    预置稿件并锁定（网页端就不能再改）
#
# 环境变量：
#   PY                指定 python 解释器；默认用 .venv/bin/python，否则 python3
#   DASHSCOPE_API_KEY 阿里云百炼 API Key（也可写在项目根 .env 里）
#   ALIYUN_ASR_URL    可选，覆盖 WebSocket endpoint
set -euo pipefail

cd "$(dirname "$0")"

if [ -z "${PY:-}" ]; then
  if [ -x ".venv/bin/python" ]; then PY="$PWD/.venv/bin/python"; else PY="python3"; fi
fi
if [ ! -x "$PY" ] && ! command -v "$PY" >/dev/null 2>&1; then
  echo "❌ 找不到解释器：$PY"
  echo "   在项目目录建一个虚拟环境：python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
  exit 1
fi

exec "$PY" server/main.py "$@"
