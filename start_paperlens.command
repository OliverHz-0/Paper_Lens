#!/usr/bin/env bash
# PaperLens 统一启动脚本（支持双击或终端直接运行）
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
HOST="${PAPERLENS_HOST:-127.0.0.1}"
PORT="${PAPERLENS_PORT:-8765}"
URL="http://${HOST}:${PORT}"

# 优先使用已安装依赖的 Python（兼容 miniconda / venv / 系统 python3）
if [[ -x "${APP_DIR}/.venv/bin/python3" ]]; then
  PY="${APP_DIR}/.venv/bin/python3"
elif [[ -x "${HOME}/miniconda3/bin/python3" ]]; then
  PY="${HOME}/miniconda3/bin/python3"
else
  PY="$(command -v python3)"
fi

cd "${APP_DIR}"

# 如果已在运行，直接打开浏览器，避免端口冲突
if curl -fsS "${URL}/api/health" >/dev/null 2>&1; then
  echo "✅ PaperLens 已在运行：${URL}"
  open "${URL}" 2>/dev/null || true
  exit 0
fi

echo "🚀 正在启动 PaperLens：${URL}"
echo "   项目目录：${APP_DIR}"
echo "   按 Ctrl+C 可停止服务"
(sleep 1.2 && open "${URL}" 2>/dev/null || true) &
exec "${PY}" -m paperlens serve --host "${HOST}" --port "${PORT}"
