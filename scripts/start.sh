#!/usr/bin/env sh
# DicomHub 一键启动脚本（Linux / macOS）
# 用法：sh scripts/start.sh [命令与参数]；例如 sh scripts/start.sh all --open
set -eu

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$root"

py=".venv/bin/python"
if [ ! -x "$py" ]; then
    echo "创建虚拟环境 .venv ..."
    python3 -m venv .venv
fi

# 首次运行或项目被移动后重新安装；可编辑模式安装，改代码无需重装。
if ! "$py" -c "import dicomhub" >/dev/null 2>&1; then
    echo "安装依赖（首次运行需要联网）..."
    "$py" -m pip install --upgrade pip
    "$py" -m pip install -e .
fi

exec "$py" -m dicomhub "$@"
