# -*- coding: utf-8 -*-
"""
谷歌表格工作表极速归档与固化工具 v3.0 (Windows & macOS 双平台桌面版)
====================================================================
入口文件：支持图形界面启动，也支持 --run-scheduled 无界面定时自动备份模式。
"""

import ctypes
import sys

# 导出核心符号以便外部测试或脚本兼容引用
from core.checkpoint import clear_checkpoint, load_checkpoint, save_checkpoint  # noqa: F401
from core.paths import (  # noqa: F401
    BACKUP_LOG_SHEET_NAME,
    BASE_DIR,
    SCOPES,
    extract_folder_id,
    extract_spreadsheet_id,
    fmt_time,
    get_app_data_dir,
    inspect_credential_file,
    quote_sheet_title,
    resource_path,
)
from core.scheduler import (  # noqa: F401
    compute_next_run,
    generate_macos_launchd_plist,
    generate_windows_schtasks_command,
    is_schedule_due,
)
from core.security import (  # noqa: F401
    append_log_file,
    delete_oauth_token,
    dpapi_protect,
    dpapi_unprotect,
    has_oauth_token,
    load_oauth_token,
    save_oauth_token,
)
from core.sheets_engine import (  # noqa: F401
    SheetsEngine,
    estimate_backup_plan,
    run_scheduled_headless,
)


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    if "--run-scheduled" in args:
        return run_scheduled_headless()

    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("google.sheet.backup.tool.v3.0")
        except Exception:
            pass

    from PyQt6.QtWidgets import QApplication
    from ui.main_window import MainWindow, apply_cross_platform_theme

    app = QApplication(sys.argv)
    apply_cross_platform_theme(app)
    w = MainWindow()
    w.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
