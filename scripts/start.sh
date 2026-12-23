#!/usr/bin/env bash
set -euo pipefail

# 兼容从根目录（Release 压缩包）或 scripts/ 目录启动
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "${SCRIPT_DIR}/backend/app/main.py" ]]; then
  ROOT_DIR="${SCRIPT_DIR}"
elif [[ -f "${SCRIPT_DIR}/../backend/app/main.py" ]]; then
  ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
else
  echo "[错误] 未找到 backend/app/main.py，请确认目录结构完整。" >&2
  exit 1
fi

HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8000}"

echo "============================================================"
echo "  洛克王国：世界 PvP 阵容攻略 & RAG 知识库 — 一键启动"
echo "============================================================"
echo

# 1. 检查 Python
if command -v python3 >/dev/null 2>&1; then
  PY_CMD="python3"
elif command -v python >/dev/null 2>&1; then
  PY_CMD="python"
else
  echo "[错误] 未检测到 Python 3，请先安装 Python 3.11+。" >&2
  exit 1
fi
echo "[1/4] 检测到 $(${PY_CMD} --version 2>&1)"

# 2. 创建/复用虚拟环境并安装依赖
VENV_DIR="${ROOT_DIR}/backend/.venv"
VENV_PY="${VENV_DIR}/bin/python"

if [[ ! -x "${VENV_PY}" ]]; then
  echo "[2/4] 首次运行：正在创建 Python 虚拟环境..."
  "${PY_CMD}" -m venv "${VENV_DIR}"
fi

DEPS_STAMP="${VENV_DIR}/.deps_installed"
if [[ ! -f "${DEPS_STAMP}" ]]; then
  echo "[2/4] 正在安装后端依赖（首次约需 1~3 分钟）..."
  "${VENV_PY}" -m pip install --upgrade pip >/dev/null 2>&1 || true
  if ! "${VENV_PY}" -m pip install -r "${ROOT_DIR}/backend/requirements.txt"; then
    echo "[提示] 默认 PyPI 安装失败，尝试切换清华镜像重试..."
    "${VENV_PY}" -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r "${ROOT_DIR}/backend/requirements.txt"
  fi
  echo "ok" > "${DEPS_STAMP}"
else
  echo "[2/4] 虚拟环境与依赖已就绪"
fi

# 3. 准备配置文件 backend/.env
if [[ ! -f "${ROOT_DIR}/backend/.env" ]]; then
  cp "${ROOT_DIR}/backend/.env.example" "${ROOT_DIR}/backend/.env"
  echo "[3/4] 已自动生成 backend/.env（请填写 LLM_API_KEY 后重启以启用 AI 问答）"
  echo "      默认管理员账号：admin / admin"
else
  echo "[3/4] 已加载配置文件 backend/.env"
fi

# 4. 初始化数据库与种子数据（幂等）
export PYTHONPATH="${ROOT_DIR}/backend"
echo "[4/4] 检查数据库与图鉴种子数据..."
cd "${ROOT_DIR}/backend"
"${VENV_PY}" "${ROOT_DIR}/deploy/docker/entrypoint.py" || echo "[警告] 初始化脚本返回非零退出码，将继续尝试启动服务..."

if [[ -f "${ROOT_DIR}/frontend/dist/index.html" ]]; then
  export SERVE_FRONTEND="true"
  export FRONTEND_DIST="${ROOT_DIR}/frontend/dist"
  echo
  echo "[启动] 完整服务（前端 + 后端）：http://${HOST}:${PORT}"
else
  export SERVE_FRONTEND="false"
  echo
  echo "[提示] 未检测到 frontend/dist/index.html，仅启动后端 API：http://${HOST}:${PORT}/docs"
  echo "       若需完整前端界面，请先在 frontend 目录执行 npm run build，或使用 Release 发行包。"
fi
echo "       按 Ctrl+C 可停止服务"
echo

exec "${VENV_PY}" -m uvicorn app.main:app --host "${HOST}" --port "${PORT}"
