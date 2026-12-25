@echo off
chcp 65001 >nul
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 goto :nopython

python -c "import os, sys; sys.stdout.reconfigure(encoding='utf-8'); name='\u8c37\u6b4c\u8868\u683c\u6781\u901f\u5f52\u6863\u5de5\u5177'; exe=os.path.join('dist', name+'.exe'); print('==> \u6b63\u5728\u68c0\u67e5\u6253\u5305\u73af\u5883\u4e0e\u6587\u4ef6\u5360\u7528\u72b6\u6001...'); (open(exe,'r+b').close() if os.path.exists(exe) else None)" 2>nul
if errorlevel 1 goto :locked

python -c "import sys; sys.stdout.reconfigure(encoding='utf-8'); import PyInstaller; v=tuple(int(x) for x in PyInstaller.__version__.split('.')[:2] if x.isdigit()); sys.exit(0 if v>=(6,0) else 2)" 2>nul
if %errorlevel% equ 2 goto :oldpyi
if errorlevel 1 goto :nopyi

python -c "import os, sys, glob, shutil, hashlib, pathlib, PyInstaller.__main__; sys.stdout.reconfigure(encoding='utf-8'); name='\u8c37\u6b4c\u8868\u683c\u6781\u901f\u5f52\u6863\u5de5\u5177'; print('==> \u6b63\u5728\u4f7f\u7528 PyInstaller \u6253\u5305 v3.0 \u5e26\u56fe\u6807\u5355\u6587\u4ef6 EXE...'); PyInstaller.__main__.run(['--noconfirm','--clean','--onefile','--windowed','--name',name,'--icon',os.path.join('assets','app_icon.ico'),'--add-data','assets/app_icon.png;assets','--add-data','assets/app_icon.ico;assets','--collect-submodules','google_auth_oauthlib','--collect-submodules','gspread','backup_tool_gui.py']); exe_p=pathlib.Path('dist')/(name+'.exe'); h=hashlib.sha256(exe_p.read_bytes()).hexdigest(); (pathlib.Path('dist')/'SHA256SUMS-Windows.txt').write_text(f'{h}  {exe_p.name}\n',encoding='utf-8'); [shutil.rmtree(d,ignore_errors=True) for d in ['build','__pycache__','core/__pycache__','ui/__pycache__','tests/__pycache__']]; [os.remove(p) for p in [name+'.spec',os.path.join('dist','local_config.json')] + glob.glob(os.path.join('dist','*.dpapi')) if os.path.exists(p)]; print('\n[OK] \u6253\u5305\u6210\u529f\u5e76\u5df2\u751f\u6210 SHA256SUMS-Windows.txt\uff01\n     \u8f93\u51fa\u6587\u4ef6\uff1adist\\' + name + '.exe\n     SHA-256\uff1a' + h + '\n')"
if errorlevel 1 goto :builderr
pause
exit /b 0

:nopython
echo [ERROR] Python 3 not found in PATH. Install Python 3.10+ from https://www.python.org/
pause
exit /b 1

:locked
python -c "import sys; sys.stdout.reconfigure(encoding='utf-8'); print('\n[WARN] \u68c0\u6d4b\u5230 dist\\\u8c37\u6b4c\u8868\u683c\u6781\u901f\u5f52\u6863\u5de5\u5177.exe \u6b63\u5728\u8fd0\u884c\u4e2d\uff0c\u8bf7\u5148\u5173\u95ed\u8f6f\u4ef6\u7a97\u53e3\u540e\u518d\u6253\u5305\uff01\n')"
pause
exit /b 1

:oldpyi
python -c "import sys; sys.stdout.reconfigure(encoding='utf-8'); print('\n[ERROR] PyInstaller \u7248\u672c\u4f4e\u4e8e 6.0.0 (CVE-2025-59042)\uff0c\u8bf7\u5148\u5347\u7ea7\uff1apip install -U \"pyinstaller>=6.0.0\"\n')"
pause
exit /b 1

:nopyi
python -c "import sys; sys.stdout.reconfigure(encoding='utf-8'); print('\n[ERROR] \u672a\u68c0\u6d4b\u5230 PyInstaller\uff0c\u8bf7\u5148\u5b89\u88c5\uff1apip install -U \"pyinstaller>=6.0.0\"\n')"
pause
exit /b 1

:builderr
python -c "import sys; sys.stdout.reconfigure(encoding='utf-8'); print('\n[ERROR] \u6253\u5305\u5931\u8d25\uff0c\u8bf7\u68c0\u67e5\u4f9d\u8d56\u662f\u5426\u5b8c\u6574\uff1apip install -r requirements.txt\n')"
pause
exit /b 1
