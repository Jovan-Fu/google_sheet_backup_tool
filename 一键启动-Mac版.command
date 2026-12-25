#!/usr/bin/env bash
set -e

cd "$(dirname "$0")"

echo ""
echo " =================================================="
echo " 谷歌表格工作表极速归档工具 v2.2 (macOS 版)"
echo " ⚡ 批量API加速  🔄 智能配额限速  📝 双端备份记录"
echo " =================================================="
echo ""

if ! command -v python3 >/dev/null 2>&1; then
    echo "❌ 未检测到 Python 3，请先前往官方网址安装：https://www.python.org/downloads/macos/"
    read -r -p "按回车键退出..."
    exit 1
fi

if [ ! -d ".venv" ]; then
    echo "📦 首次运行，正在创建独立 Python 虚拟环境 (.venv)..."
    python3 -m venv .venv
fi

source .venv/bin/activate

if ! python -c "import PyQt6, gspread, google.auth, google_auth_oauthlib" >/dev/null 2>&1; then
    echo "📥 正在安装所需官方依赖库..."
    python -m pip install --upgrade pip
    python -m pip install -r requirements.txt
fi

exec python backup_tool_gui.py
