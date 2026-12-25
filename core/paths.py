# -*- coding: utf-8 -*-
"""跨平台路径解析、资源定位、Google 链接/ID 严格提取与通用工具"""

import json
import os
import re
import sys

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    # 指向项目根目录（core/ 的上一级）
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

BACKUP_LOG_SHEET_NAME = "备份记录"
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

_GOOGLE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{15,}$")


def resource_path(rel_path):
    """获取打包内嵌资源路径（兼容 Windows --onefile _MEIPASS、macOS .app Resources 与源码模式）"""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, rel_path))
    candidates.append(os.path.join(BASE_DIR, rel_path))
    if sys.platform == "darwin" and getattr(sys, "frozen", False):
        candidates.append(os.path.normpath(os.path.join(BASE_DIR, "..", "Resources", rel_path)))
    for p in candidates:
        if os.path.exists(p):
            return p
    return candidates[0]


def get_app_data_dir(create=False):
    """返回符合各操作系统规范的用户私有数据目录"""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        adir = os.path.join(base, "google_sheet_backup_tool")
    elif sys.platform == "darwin":
        adir = os.path.join(os.path.expanduser("~"), "Library", "Application Support", "google_sheet_backup_tool")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
        adir = os.path.join(base, "google_sheet_backup_tool")
    if create:
        os.makedirs(adir, exist_ok=True)
        if sys.platform != "win32":
            try:
                os.chmod(adir, 0o700)
            except Exception:
                pass
    return adir


def get_config_file(create_dir=False):
    return os.path.join(get_app_data_dir(create=create_dir), "local_config.json")


def get_legacy_config_file():
    return os.path.join(BASE_DIR, "local_config.json")


def get_log_dir(create=False):
    ldir = os.path.join(get_app_data_dir(create=create), "logs")
    if create:
        os.makedirs(ldir, exist_ok=True)
        if sys.platform != "win32":
            try:
                os.chmod(ldir, 0o700)
            except Exception:
                pass
    return ldir


def get_checkpoint_dir(create=False):
    cdir = os.path.join(get_app_data_dir(create=create), "checkpoints")
    if create:
        os.makedirs(cdir, exist_ok=True)
        if sys.platform != "win32":
            try:
                os.chmod(cdir, 0o700)
            except Exception:
                pass
    return cdir


def extract_spreadsheet_id(s):
    if not s:
        return ""
    raw = s.strip()
    m = re.search(r"/spreadsheets/d/([a-zA-Z0-9_-]{15,})", raw)
    if m:
        return m.group(1)
    if "://" in raw or "/" in raw:
        return ""
    return raw if _GOOGLE_ID_RE.fullmatch(raw) else ""


def extract_folder_id(s):
    if not s:
        return ""
    raw = s.strip()
    if "/spreadsheets/d/" in raw:
        return ""
    m = re.search(r"folders/([a-zA-Z0-9_-]{15,})", raw)
    if m:
        return m.group(1)
    m2 = re.search(r"[?&]id=([a-zA-Z0-9_-]{15,})", raw)
    if m2:
        return m2.group(1)
    if "://" in raw or "/" in raw:
        return ""
    return raw if _GOOGLE_ID_RE.fullmatch(raw) else ""


def inspect_credential_file(file_path):
    if not file_path or not os.path.exists(file_path):
        return None, "文件不存在"
    try:
        with open(file_path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
        if data.get("type") == "service_account":
            return "service_account", data.get("client_email", "")
        if "installed" in data or "web" in data:
            inner = data.get("installed") or data.get("web")
            return "oauth_client", inner.get("client_id", "")
        return "unknown", "未知格式"
    except Exception as e:
        return "error", str(e)


def fmt_time(seconds):
    """把秒数格式化为易读字符串"""
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return f"{seconds}秒"
    if seconds < 3600:
        return f"{seconds // 60}分{seconds % 60}秒"
    h = seconds // 3600
    m = (seconds % 3600) // 60
    return f"{h}小时{m}分"


def quote_sheet_title(title):
    """将工作表名称安全转义为 A1 表示法（处理空格、特殊字符与单引号）"""
    return "'" + str(title).replace("'", "''") + "'"
