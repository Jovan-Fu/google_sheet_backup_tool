#!/usr/bin/env bash
set -e

cd "$(dirname "$0")"

echo "=== 正在打包 macOS 原生应用 (.app 与 .dmg) ==="

if ! command -v python3 >/dev/null 2>&1; then
    echo "❌ 未检测到 python3，请先安装 Python 3.10+ (https://www.python.org/)"
    exit 1
fi

if [ ! -d ".venv_build" ]; then
    python3 -m venv .venv_build
fi
source .venv_build/bin/activate

python -m pip install --upgrade pip
python -m pip install -r requirements.txt "pyinstaller>=6.0.0"

rm -rf build dist "谷歌表格极速归档工具.spec"

python -m PyInstaller --noconfirm --clean --windowed \
    --name "谷歌表格极速归档工具" \
    --icon "assets/app_icon.icns" \
    --osx-bundle-identifier "com.googlesheet.backuptool" \
    --add-data "assets/app_icon.png:assets" \
    --collect-submodules google_auth_oauthlib \
    --collect-submodules gspread \
    --collect-submodules keyring \
    backup_tool_gui.py

rm -rf build "谷歌表格极速归档工具.spec"

if command -v hdiutil >/dev/null 2>&1; then
    echo "正在生成 macOS DMG 安装镜像..."
    hdiutil create -volname "谷歌表格极速归档工具" \
        -srcfolder "dist/谷歌表格极速归档工具.app" \
        -ov -format UDZO \
        "dist/谷歌表格极速归档工具-macOS.dmg"
    shasum -a 256 "dist/谷歌表格极速归档工具-macOS.dmg" > "dist/SHA256SUMS-macOS.txt"
fi

echo "✅ 打包完成！输出文件位于 dist/谷歌表格极速归档工具.app 及 dist/谷歌表格极速归档工具-macOS.dmg"
