@echo off
chcp 65001 >nul
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 goto :nopython

python -c "import sys; sys.stdout.reconfigure(encoding='utf-8'); print('\n========================================================\n  \u8c37\u6b4c\u8868\u683c\u5de5\u4f5c\u8868\u6781\u901f\u5f52\u6863\u5de5\u5177 v2.2 (Win / macOS)\n  [Batch API]  [60/min Quota Guard]  [Dual Backup Log]\n========================================================\n')"
python backup_tool_gui.py
if errorlevel 1 goto :runerr
exit /b 0

:nopython
echo.
echo [ERROR] Python 3 was not found in PATH.
echo Please install Python 3.10+ from https://www.python.org/downloads/
echo (Make sure to check "Add python.exe to PATH" during installation)
echo.
pause
exit /b 1

:runerr
python -c "import sys; sys.stdout.reconfigure(encoding='utf-8'); print('\n[ERROR] \u7a0b\u5e8f\u8fd0\u884c\u51fa\u9519\uff0c\u8bf7\u5148\u5b89\u88c5\u4f9d\u8d56\uff1apip install -r requirements.txt\n')" 2>nul
pause
exit /b 1
