# -*- coding: utf-8 -*-
"""主窗口 UI（单表选择性归档 / 批量多表全量备份 / ⏰ 定时自动备份 + 共用日志与跨平台主题）"""

import datetime
import json
import os
import sys
import threading
import time

from PyQt6.QtCore import Qt, QThread, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QDesktopServices, QFont, QIcon, QPalette
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from core.checkpoint import clear_checkpoint, load_checkpoint
from core.paths import (
    BASE_DIR,
    extract_folder_id,
    extract_spreadsheet_id,
    get_app_data_dir,
    get_config_file,
    get_legacy_config_file,
    get_log_dir,
    inspect_credential_file,
    resource_path,
)
from core.scheduler import (
    WEEKDAY_NAMES,
    compute_next_run,
    generate_macos_launchd_plist,
    generate_windows_schtasks_command,
    is_schedule_due,
)
from core.security import append_log_file, delete_oauth_token, has_oauth_token
from core.sheets_engine import SheetsEngine, estimate_backup_plan
from ui.dialogs import OAuthWaitDialog, PreflightDialog


def load_app_icon():
    icon_order = (
        [os.path.join("assets", "app_icon.ico"), os.path.join("assets", "app_icon.png")]
        if sys.platform == "win32"
        else [os.path.join("assets", "app_icon.png"), os.path.join("assets", "app_icon.icns")]
    )
    for rel in icon_order:
        p = resource_path(rel)
        if os.path.exists(p):
            ico = QIcon(p)
            if not ico.isNull():
                return ico
    return QIcon()


def apply_cross_platform_theme(app):
    """统一跨平台清爽亮色主题与原生字体（完美兼容 Windows 高分屏与 macOS 深色模式/Retina）"""
    app.setStyle("Fusion")
    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, QColor("#f8f9fa"))
    pal.setColor(QPalette.ColorRole.WindowText, QColor("#202124"))
    pal.setColor(QPalette.ColorRole.Base, QColor("#ffffff"))
    pal.setColor(QPalette.ColorRole.AlternateBase, QColor("#f1f3f4"))
    pal.setColor(QPalette.ColorRole.ToolTipBase, QColor("#ffffff"))
    pal.setColor(QPalette.ColorRole.ToolTipText, QColor("#202124"))
    pal.setColor(QPalette.ColorRole.Text, QColor("#202124"))
    pal.setColor(QPalette.ColorRole.Button, QColor("#ffffff"))
    pal.setColor(QPalette.ColorRole.ButtonText, QColor("#202124"))
    pal.setColor(QPalette.ColorRole.BrightText, QColor("#d93025"))
    pal.setColor(QPalette.ColorRole.Highlight, QColor("#1a73e8"))
    pal.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor("#9aa0a6"))
    pal.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor("#9aa0a6"))
    app.setPalette(pal)

    if sys.platform == "darwin":
        font = QFont("PingFang SC", 13)
        font.setStyleHint(QFont.StyleHint.SansSerif)
        app.setFont(font)
    elif sys.platform == "win32":
        app.setFont(QFont("Microsoft YaHei", 9))
    else:
        app.setFont(QFont("Sans Serif", 10))

    ico = load_app_icon()
    if not ico.isNull():
        app.setWindowIcon(ico)


class WorkerThread(QThread):
    progress_signal = pyqtSignal(int, str)
    log_signal = pyqtSignal(str)
    oauth_url_signal = pyqtSignal(str)
    finished_signal = pyqtSignal(bool, str, str)

    def __init__(self, task_type, params):
        super().__init__()
        self.task_type = task_type
        self.params = params
        self.cancel_oauth_event = threading.Event()

    def run(self):
        try:
            cred_file = self.params.get("cred_file", "")
            if not cred_file or not os.path.exists(cred_file):
                raise RuntimeError("请先选择有效的 Google 授权凭据 (.json) 文件！")
            self.progress_signal.emit(8, "正在验证授权凭据...")
            engine = SheetsEngine(
                on_progress=lambda p, m: self.progress_signal.emit(p, m),
                on_log=lambda s: self.log_signal.emit(s),
                on_oauth_url=lambda u: self.oauth_url_signal.emit(u),
                cancel_oauth_event=self.cancel_oauth_event,
                is_interrupted=self.isInterruptionRequested,
            )
            allow_oauth = self.params.get("allow_interactive_oauth", True)
            gc = engine.build_client(cred_file, allow_interactive_oauth=allow_oauth)

            if self.task_type == "fetch_sheets":
                res = engine.fetch_sheets(gc, self.params.get("sheet_url", ""))
                self.finished_signal.emit(True, json.dumps(res, ensure_ascii=False), "fetch_sheets")
            elif self.task_type == "execute_backup":
                msg = engine.execute_backup(gc, self.params)
                self.finished_signal.emit(True, msg, "execute_backup")
            elif self.task_type in ("batch_multi", "scheduled_run"):
                summary, _ = engine.execute_batch_multi(gc, self.params)
                self.finished_signal.emit(True, summary, self.task_type)
        except Exception as e:
            msg = str(e)
            if "caller does not have permission" in msg or "403" in msg:
                msg += (
                    "\n\n💡【权限不足】：\n"
                    "• 服务账号：请在 Google 表格右上角【共享】里把服务账号邮箱设为【编辑者】\n"
                    "• OAuth账号：请确认登录账号有权限访问该表格"
                )
            self.finished_signal.emit(False, msg, self.task_type)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("谷歌表格工作表极速归档工具 v3.0 (⚡ 预检 · 断点续传 · 定时自动备份)")
        app_ico = load_app_icon()
        if not app_ico.isNull():
            self.setWindowIcon(app_ico)
        self.resize(940, 960)
        self.setMinimumSize(820, 740)
        self.all_sheets = []
        self._loaded_sheet_id = ""
        self._current_checkpoint = None
        self.config = self._load_config()
        self.worker = None
        self.oauth_dialog = None
        self._t_start = None
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick_elapsed)

        self.init_ui()

        # 软件内定时调度检查器（每 30 秒检查一次是否到达预定备份时间）
        self._sched_timer = QTimer(self)
        self._sched_timer.timeout.connect(self._check_in_app_schedule)
        self._sched_timer.start(30_000)

    def _load_config(self):
        cfg_file = get_config_file(create_dir=False)
        if os.path.exists(cfg_file):
            try:
                with open(cfg_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        legacy = get_legacy_config_file()
        if os.path.exists(legacy):
            try:
                with open(legacy, "r", encoding="utf-8") as f:
                    data = json.load(f)
                get_app_data_dir(create=True)
                with open(cfg_file, "w", encoding="utf-8") as wf:
                    json.dump(data, wf, ensure_ascii=False, indent=2)
                try:
                    os.remove(legacy)
                except Exception:
                    pass
                return data
            except Exception:
                pass
        return {}

    def _collect_schedule_cfg(self):
        raw_urls = self.edit_sched_urls.toPlainText().strip()
        urls = [line.strip() for line in raw_urls.splitlines() if line.strip()]
        prev = self.config.get("schedule", {})
        return {
            "enabled": self.chk_sched_enable.isChecked(),
            "frequency": "daily" if self.cmb_sched_freq.currentIndex() == 1 else "weekly",
            "weekday": self.cmb_sched_day.currentIndex(),
            "hour": self.spin_sched_hour.value(),
            "minute": self.spin_sched_min.value(),
            "urls": urls,
            "folder_url": self.edit_sched_folder.text().strip(),
            "inherit_permissions": self.chk_sched_perms.isChecked(),
            "last_run_slot": prev.get("last_run_slot", ""),
            "last_run_status": prev.get("last_run_status", ""),
        }

    def _save_config(self):
        self.config.update({
            "cred_file": self.edit_cred.text().strip(),
            "sheet_url": self.edit_url.text().strip(),
            "folder_url": self.edit_folder.text().strip(),
            "delete_from_master": self.chk_delete.isChecked(),
            "freeze_master_summary": self.chk_freeze.isChecked(),
            "inherit_permissions": self.chk_inherit_perms.isChecked(),
            "naming_mode": "custom" if self.radio_custom.isChecked() else "orig",
            "custom_name": self.edit_custom_name.text().strip(),
            "batch_folder_url": self.edit_batch_folder.text().strip(),
            "batch_delete": self.chk_batch_delete.isChecked(),
            "batch_freeze_summary": self.chk_batch_freeze.isChecked(),
            "batch_inherit_permissions": self.chk_batch_inherit_perms.isChecked(),
            "schedule": self._collect_schedule_cfg(),
        })
        try:
            cfg_file = get_config_file(create_dir=True)
            with open(cfg_file, "w", encoding="utf-8") as f:
                json.dump(self.config, f, ensure_ascii=False, indent=2)
            if sys.platform != "win32":
                try:
                    os.chmod(cfg_file, 0o600)
                except Exception:
                    pass
        except Exception:
            pass

    # ── UI 构建 ──────────────────────────────────────────────
    def init_ui(self):
        root = QWidget()
        vbox = QVBoxLayout(root)
        vbox.setContentsMargins(12, 12, 12, 12)
        vbox.setSpacing(8)

        vbox.addWidget(self._build_auth_group())

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_tab_single(), "📊 单表选择性归档")
        self.tabs.addTab(self._build_tab_batch(), "📦 批量多表全量备份")
        self.tabs.addTab(self._build_tab_schedule(), "⏰ 定时自动备份")
        self.tabs.currentChanged.connect(self._on_tab_changed)
        vbox.addWidget(self.tabs, stretch=1)

        # 共用实时运行日志 + 一键打开日志目录
        grp_log = QGroupBox("实时运行日志（自动按日落盘保存）")
        ll = QVBoxLayout(grp_log)
        ll.setContentsMargins(8, 4, 8, 6)
        h_log_bar = QHBoxLayout()
        lbl_log_tip = QLabel("所有执行明细、配额冷却与断点状态均自动写入本地日志文件，关闭窗口不丢失")
        lbl_log_tip.setStyleSheet("color:#5f6368; font-size:11px;")
        h_log_bar.addWidget(lbl_log_tip)
        h_log_bar.addStretch()
        btn_open_log = QPushButton("📂 打开日志目录")
        btn_open_log.setStyleSheet("padding:2px 10px; font-size:11px;")
        btn_open_log.clicked.connect(self._open_log_dir)
        h_log_bar.addWidget(btn_open_log)
        ll.addLayout(h_log_bar)

        self.batch_log = QTextEdit()
        self.batch_log.setReadOnly(True)
        self.batch_log.setMinimumHeight(80)
        self.batch_log.setMaximumHeight(115)
        self.batch_log.setPlaceholderText("运行过程中的复制进度、完整性校验、断点恢复与备份记录写入状态将在此实时显示...")
        self.batch_log.setStyleSheet("font-family: Menlo, Consolas, monospace; font-size: 11px; background:#fafafa; color:#202124;")
        ll.addWidget(self.batch_log)
        vbox.addWidget(grp_log)

        h_status = QHBoxLayout()
        self.lbl_status = QLabel("就绪")
        self.lbl_status.setStyleSheet("color:#5f6368;")
        h_status.addWidget(self.lbl_status, stretch=1)
        self.lbl_elapsed = QLabel("")
        self.lbl_elapsed.setStyleSheet("color:#1a73e8; font-weight:bold;")
        h_status.addWidget(self.lbl_elapsed)
        vbox.addLayout(h_status)

        self.progress_bar = QProgressBar()
        self.progress_bar.setValue(0)
        vbox.addWidget(self.progress_bar)

        self.btn_run = QPushButton("🔍 预检并开始备份（支持断点续传 · 保留数字与日期类型）")
        self.btn_run.setFixedHeight(46)
        self.btn_run.setStyleSheet(
            "background:#1e8e3e;color:white;font-size:15px;font-weight:bold;border-radius:6px;"
        )
        self.btn_run.clicked.connect(self.on_start)
        vbox.addWidget(self.btn_run)

        self.setCentralWidget(root)
        self._refresh_cred_info(self.edit_cred.text())
        self._update_schedule_preview()

    def _on_tab_changed(self, idx):
        if idx == 2:
            self.btn_run.setText("▶️ 立即按当前定时配置试跑一次备份")
        else:
            self.btn_run.setText("🔍 预检并开始备份（支持断点续传 · 保留数字与日期类型）")

    def _open_log_dir(self):
        ldir = get_log_dir(create=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(ldir))

    def _build_auth_group(self):
        grp = QGroupBox("1. Google 授权凭据文件")
        lay = QVBoxLayout(grp)

        h1 = QHBoxLayout()
        h1.addWidget(QLabel("凭据文件:"))
        self.edit_cred = QLineEdit()
        self.edit_cred.setPlaceholderText("请点击【浏览】选择 credentials.json 或 service_account.json ...")
        cred = self.config.get("cred_file", "")
        if not cred or not os.path.exists(cred):
            for c in [
                os.path.join(BASE_DIR, "service_account.json"),
                os.path.join(BASE_DIR, "oauth_credentials.json"),
            ]:
                if os.path.exists(c):
                    cred = c
                    break
        self.edit_cred.setText(cred)
        self.edit_cred.textChanged.connect(self._refresh_cred_info)
        h1.addWidget(self.edit_cred)
        btn_br = QPushButton("📁 浏览选择...")
        btn_br.setStyleSheet("padding:4px 12px;")
        btn_br.clicked.connect(self._browse_cred)
        h1.addWidget(btn_br)
        lay.addLayout(h1)

        h2 = QHBoxLayout()
        self.lbl_cred_info = QLabel("凭据状态: 未选择")
        self.lbl_cred_info.setStyleSheet("font-size:12px;color:#5f6368;")
        h2.addWidget(self.lbl_cred_info)
        h2.addStretch()
        self.btn_reauth = QPushButton("🔑 重新验证授权")
        self.btn_reauth.setStyleSheet("padding:4px 12px;color:#b06000;border:1px solid #e8a000;")
        self.btn_reauth.setVisible(False)
        self.btn_reauth.clicked.connect(self._on_reauth)
        h2.addWidget(self.btn_reauth)
        self.btn_copy_email = QPushButton("📋 复制邮箱 → 在表格【共享】")
        self.btn_copy_email.setVisible(False)
        self.btn_copy_email.clicked.connect(self._copy_email)
        h2.addWidget(self.btn_copy_email)
        lay.addLayout(h2)
        return grp

    def _build_tab_single(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 8, 0, 0)
        lay.setSpacing(8)

        grp_conn = QGroupBox("2. 母表链接与目标文件夹")
        lc = QVBoxLayout(grp_conn)
        h_url = QHBoxLayout()
        h_url.addWidget(QLabel("母表链接:"))
        self.edit_url = QLineEdit()
        self.edit_url.setPlaceholderText("https://docs.google.com/spreadsheets/d/... 或纯ID")
        self.edit_url.setText(self.config.get("sheet_url", ""))
        self.edit_url.textChanged.connect(self._on_url_changed)
        h_url.addWidget(self.edit_url)
        self.btn_load = QPushButton("🔄 读取工作表")
        self.btn_load.setStyleSheet("background:#1a73e8;color:white;font-weight:bold;padding:5px 15px;")
        self.btn_load.clicked.connect(self._on_load)
        h_url.addWidget(self.btn_load)
        lc.addLayout(h_url)

        h_folder = QHBoxLayout()
        h_folder.addWidget(QLabel("目标文件夹 (可选):"))
        self.edit_folder = QLineEdit()
        self.edit_folder.setPlaceholderText("https://drive.google.com/drive/folders/... (空=根目录)")
        self.edit_folder.setText(self.config.get("folder_url", ""))
        h_folder.addWidget(self.edit_folder)
        lc.addLayout(h_folder)

        # 断点续传提示条（有未完成断点时显示）
        h_ckpt = QHBoxLayout()
        self.lbl_ckpt_banner = QLabel("")
        self.lbl_ckpt_banner.setStyleSheet(
            "background:#e8f0fe; color:#1967d2; padding:4px 8px; border-radius:4px; font-weight:bold; font-size:12px;"
        )
        self.lbl_ckpt_banner.setVisible(False)
        h_ckpt.addWidget(self.lbl_ckpt_banner, stretch=1)
        self.btn_clear_ckpt = QPushButton("🗑️ 清除旧断点")
        self.btn_clear_ckpt.setVisible(False)
        self.btn_clear_ckpt.clicked.connect(self._clear_current_checkpoint)
        h_ckpt.addWidget(self.btn_clear_ckpt)
        lc.addLayout(h_ckpt)
        lay.addWidget(grp_conn)

        grp_tools = QGroupBox("3. 智能规律分类与批量快速选择")
        lt = QVBoxLayout(grp_tools)
        self.pattern_scroll = QScrollArea()
        self.pattern_scroll.setFixedHeight(44)
        self.pattern_scroll.setWidgetResizable(True)
        self.pattern_container = QWidget()
        self.pattern_layout = QHBoxLayout(self.pattern_container)
        self.pattern_layout.setContentsMargins(0, 0, 0, 0)
        self.pattern_layout.setSpacing(6)
        self.pattern_scroll.setWidget(self.pattern_container)
        lt.addWidget(self.pattern_scroll)

        h_quick = QHBoxLayout()
        for label, fn in [
            ("✂️ 选前50%", lambda: self._select_half("first")),
            ("✂️ 选后50%", lambda: self._select_half("last")),
            ("全选", lambda: self._toggle_all(True)),
            ("清空", lambda: self._toggle_all(False)),
        ]:
            b = QPushButton(label)
            b.setStyleSheet("background:#fef7e0;color:#b06000;font-weight:bold;" if "%" in label else "")
            b.clicked.connect(fn)
            h_quick.addWidget(b)
        self.edit_filter = QLineEdit()
        self.edit_filter.setPlaceholderText("🔍 搜索工作表名...")
        self.edit_filter.textChanged.connect(self._filter_table)
        h_quick.addWidget(self.edit_filter)
        self.lbl_sel_count = QLabel("已选: 0 个")
        self.lbl_sel_count.setStyleSheet("font-weight:bold;color:#1a73e8;font-size:13px;")
        h_quick.addWidget(self.lbl_sel_count)
        lt.addLayout(h_quick)
        lay.addWidget(grp_tools)

        self.table = QTableWidget()
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["勾选", "序号", "工作表名称", "分类规律"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        lay.addWidget(self.table, stretch=1)

        grp_name = QGroupBox("4. 备份文档命名规则")
        ln = QVBoxLayout(grp_name)
        self.naming_grp = QButtonGroup(self)
        h_n1 = QHBoxLayout()
        self.radio_orig = QRadioButton("📄 原表名 + 日期")
        self.radio_orig.setChecked(self.config.get("naming_mode", "orig") != "custom")
        self.radio_orig.setStyleSheet("font-weight:bold;")
        self.naming_grp.addButton(self.radio_orig, 0)
        h_n1.addWidget(self.radio_orig)
        self.lbl_prev1 = QLabel()
        self.lbl_prev1.setStyleSheet("color:#5f6368;font-size:11px;")
        h_n1.addWidget(self.lbl_prev1)
        h_n1.addStretch()
        ln.addLayout(h_n1)

        h_n2 = QHBoxLayout()
        self.radio_custom = QRadioButton("✏️ 自定义名称 + 日期  →")
        self.radio_custom.setChecked(self.config.get("naming_mode", "orig") == "custom")
        self.radio_custom.setStyleSheet("font-weight:bold;")
        self.naming_grp.addButton(self.radio_custom, 1)
        h_n2.addWidget(self.radio_custom)
        self.edit_custom_name = QLineEdit()
        self.edit_custom_name.setPlaceholderText("输入名称，如：张三 / 销售部 / 2026年结算")
        self.edit_custom_name.setText(self.config.get("custom_name", ""))
        self.edit_custom_name.setFixedWidth(280)
        self.edit_custom_name.textChanged.connect(self._update_name_preview)
        h_n2.addWidget(self.edit_custom_name)
        self.lbl_prev2 = QLabel()
        self.lbl_prev2.setStyleSheet("color:#5f6368;font-size:11px;")
        h_n2.addWidget(self.lbl_prev2)
        h_n2.addStretch()
        ln.addLayout(h_n2)
        self.naming_grp.buttonClicked.connect(self._update_name_preview)
        lay.addWidget(grp_name)

        grp_opt = QGroupBox("5. 核心安全开关")
        lo = QVBoxLayout(grp_opt)
        self.chk_delete = QCheckBox("备份完成后，从母表中删除已备份的 Sheet（解决卡顿，彻底瘦身；建议无人编辑时勾选）")
        self.chk_delete.setChecked(False)
        lo.addWidget(self.chk_delete)
        self.chk_freeze = QCheckBox("🛡️ 防 #REF! 保护：删除底表前，将母表汇总表数据写死为纯值")
        self.chk_freeze.setChecked(self.config.get("freeze_master_summary", True))
        self.chk_freeze.setStyleSheet("color:#b06000;font-weight:bold;")
        lo.addWidget(self.chk_freeze)
        self.chk_inherit_perms = QCheckBox("🔑 继承原文档共享权限（自动将母表的协作者权限同步到备份文档，不发邮件打扰）")
        self.chk_inherit_perms.setChecked(self.config.get("inherit_permissions", True))
        self.chk_inherit_perms.setStyleSheet("color:#1a73e8;font-weight:bold;")
        lo.addWidget(self.chk_inherit_perms)
        lay.addWidget(grp_opt)

        self._update_name_preview()
        return w

    def _build_tab_batch(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 8, 0, 0)
        lay.setSpacing(8)

        grp_urls = QGroupBox("2. 要批量备份的 Google Sheets 链接或 ID 列表（每行一个）")
        lu = QVBoxLayout(grp_urls)
        self.edit_batch_urls = QTextEdit()
        self.edit_batch_urls.setPlaceholderText(
            "每行粘贴一个 Google Sheets 链接或表格 ID，例如：\n"
            "https://docs.google.com/spreadsheets/d/abc123.../edit\n"
            "https://docs.google.com/spreadsheets/d/xyz456.../edit\n"
            "...\n\n"
            "每个表格的所有工作表将全量备份（保留真实数字/日期类型），自动支持断点续传"
        )
        self.edit_batch_urls.setStyleSheet("font-family: Menlo, Consolas, monospace; font-size: 11px; background:#ffffff; color:#202124;")
        lu.addWidget(self.edit_batch_urls)
        lay.addWidget(grp_urls, stretch=1)

        grp_bopt = QGroupBox("3. 批量备份设置")
        lb = QVBoxLayout(grp_bopt)
        h_bf = QHBoxLayout()
        h_bf.addWidget(QLabel("目标文件夹 (可选):"))
        self.edit_batch_folder = QLineEdit()
        self.edit_batch_folder.setPlaceholderText("https://drive.google.com/drive/folders/... (空=根目录)")
        self.edit_batch_folder.setText(self.config.get("batch_folder_url", ""))
        h_bf.addWidget(self.edit_batch_folder)
        lb.addLayout(h_bf)
        self.chk_batch_delete = QCheckBox("备份完成后，从各母表中删除已备份的 Sheet（全量清理；建议无人编辑时勾选）")
        self.chk_batch_delete.setChecked(False)
        lb.addWidget(self.chk_batch_delete)
        self.chk_batch_freeze = QCheckBox("🛡️ 防 #REF! 保护（删除时固化留存汇总表）")
        self.chk_batch_freeze.setChecked(self.config.get("batch_freeze_summary", True))
        self.chk_batch_freeze.setStyleSheet("color:#b06000;font-weight:bold;")
        lb.addWidget(self.chk_batch_freeze)
        self.chk_batch_inherit_perms = QCheckBox("🔑 继承各原文档共享权限（自动同步协作者权限到对应备份文档，不发邮件打扰）")
        self.chk_batch_inherit_perms.setChecked(self.config.get("batch_inherit_permissions", True))
        self.chk_batch_inherit_perms.setStyleSheet("color:#1a73e8;font-weight:bold;")
        lb.addWidget(self.chk_batch_inherit_perms)
        lay.addWidget(grp_bopt)
        return w

    def _build_tab_schedule(self):
        sched = self.config.get("schedule", {})
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 8, 0, 0)
        lay.setSpacing(8)

        grp_cfg = QGroupBox("2. 定时自动备份计划（为防误删，定时任务强制仅备份不删母表）")
        lc = QVBoxLayout(grp_cfg)

        h1 = QHBoxLayout()
        self.chk_sched_enable = QCheckBox("启用软件内自动定时备份（软件保持运行，到点自动执行）")
        self.chk_sched_enable.setChecked(bool(sched.get("enabled", False)))
        self.chk_sched_enable.setStyleSheet("font-weight:bold; color:#1e8e3e;")
        self.chk_sched_enable.stateChanged.connect(self._update_schedule_preview)
        h1.addWidget(self.chk_sched_enable)
        h1.addStretch()
        lc.addLayout(h1)

        h2 = QHBoxLayout()
        h2.addWidget(QLabel("执行频率:"))
        self.cmb_sched_freq = QComboBox()
        self.cmb_sched_freq.addItems(["每周定时", "每天定时"])
        self.cmb_sched_freq.setCurrentIndex(1 if sched.get("frequency") == "daily" else 0)
        self.cmb_sched_freq.currentIndexChanged.connect(self._update_schedule_preview)
        h2.addWidget(self.cmb_sched_freq)

        self.cmb_sched_day = QComboBox()
        self.cmb_sched_day.addItems(WEEKDAY_NAMES)
        self.cmb_sched_day.setCurrentIndex(int(sched.get("weekday", 6)))  # 默认周日
        self.cmb_sched_day.currentIndexChanged.connect(self._update_schedule_preview)
        h2.addWidget(self.cmb_sched_day)

        h2.addWidget(QLabel("时间:"))
        self.spin_sched_hour = QSpinBox()
        self.spin_sched_hour.setRange(0, 23)
        self.spin_sched_hour.setValue(int(sched.get("hour", 3)))
        self.spin_sched_hour.setSuffix(" 时")
        self.spin_sched_hour.valueChanged.connect(self._update_schedule_preview)
        h2.addWidget(self.spin_sched_hour)

        self.spin_sched_min = QSpinBox()
        self.spin_sched_min.setRange(0, 59)
        self.spin_sched_min.setValue(int(sched.get("minute", 0)))
        self.spin_sched_min.setSuffix(" 分")
        self.spin_sched_min.valueChanged.connect(self._update_schedule_preview)
        h2.addWidget(self.spin_sched_min)
        h2.addStretch()
        lc.addLayout(h2)

        self.lbl_sched_next = QLabel("")
        self.lbl_sched_next.setStyleSheet("color:#1a73e8; font-weight:bold; font-size:12px;")
        lc.addWidget(self.lbl_sched_next)

        h_sf = QHBoxLayout()
        h_sf.addWidget(QLabel("目标文件夹 (可选):"))
        self.edit_sched_folder = QLineEdit()
        self.edit_sched_folder.setPlaceholderText("https://drive.google.com/drive/folders/... (空=根目录)")
        self.edit_sched_folder.setText(sched.get("folder_url", ""))
        h_sf.addWidget(self.edit_sched_folder)
        lc.addLayout(h_sf)

        self.chk_sched_perms = QCheckBox("🔑 继承各原文档共享权限")
        self.chk_sched_perms.setChecked(sched.get("inherit_permissions", True))
        lc.addWidget(self.chk_sched_perms)
        lay.addWidget(grp_cfg)

        grp_surls = QGroupBox("3. 定时要自动备份的 Google Sheets 链接或 ID（每行一个）")
        lu = QVBoxLayout(grp_surls)
        self.edit_sched_urls = QTextEdit()
        self.edit_sched_urls.setPlaceholderText("每行粘贴一个需要定期自动全量备份的 Google Sheets 链接或 ID...")
        self.edit_sched_urls.setText("\n".join(sched.get("urls", [])))
        self.edit_sched_urls.setStyleSheet("font-family: Menlo, Consolas, monospace; font-size: 11px; background:#ffffff; color:#202124;")
        lu.addWidget(self.edit_sched_urls)
        lay.addWidget(grp_surls, stretch=1)

        grp_sys = QGroupBox("4. 保存配置 & 无人值守系统级计划任务（关掉软件也能凌晨自动跑）")
        ls = QHBoxLayout(grp_sys)
        b_save = QPushButton("💾 保存定时配置")
        b_save.setStyleSheet("background:#1a73e8; color:white; font-weight:bold; padding:6px 14px;")
        b_save.clicked.connect(self._on_save_schedule)
        ls.addWidget(b_save)

        b_win = QPushButton("🪟 复制 Windows 任务计划命令")
        b_win.setStyleSheet("padding:6px 12px;")
        b_win.clicked.connect(self._copy_win_schtasks)
        ls.addWidget(b_win)

        b_mac = QPushButton("🍎 复制 macOS launchd 定时配置")
        b_mac.setStyleSheet("padding:6px 12px;")
        b_mac.clicked.connect(self._copy_mac_launchd)
        ls.addWidget(b_mac)
        lay.addWidget(grp_sys)

        return w

    def _update_schedule_preview(self, *_):
        self.cmb_sched_day.setVisible(self.cmb_sched_freq.currentIndex() == 0)
        cfg = self._collect_schedule_cfg()
        nxt = compute_next_run(cfg)
        last_slot = cfg.get("last_run_slot") or "尚未执行"
        last_st = cfg.get("last_run_status") or ""
        status_txt = f"{last_slot} {last_st}".strip()
        if cfg["enabled"]:
            self.lbl_sched_next.setText(
                f"🟢 已启用 | 下次预计执行：{nxt.strftime('%Y-%m-%d %H:%M')}（{WEEKDAY_NAMES[nxt.weekday()]}） | 上次执行：{status_txt}"
            )
            self.lbl_sched_next.setStyleSheet("color:#1e8e3e; font-weight:bold; font-size:12px;")
        else:
            self.lbl_sched_next.setText(
                f"⚪ 尚未启用软件内定时 | 若启用下次为：{nxt.strftime('%Y-%m-%d %H:%M')} | 上次执行：{status_txt}"
            )
            self.lbl_sched_next.setStyleSheet("color:#5f6368; font-size:12px;")

    def _on_save_schedule(self):
        raw_folder = self.edit_sched_folder.text().strip()
        if raw_folder and not extract_folder_id(raw_folder):
            QMessageBox.warning(self, "提示", "定时备份目标文件夹链接或 ID 格式无效！")
            return
        self._save_config()
        self._update_schedule_preview()
        QMessageBox.information(self, "已保存", "定时自动备份配置已安全保存至本地配置目录！")

    def _copy_win_schtasks(self):
        self._save_config()
        cmd = generate_windows_schtasks_command(self._collect_schedule_cfg())
        QApplication.clipboard().setText(cmd)
        QMessageBox.information(
            self,
            "已复制 Windows 任务计划命令",
            f"已复制以下命令到剪贴板：\n\n{cmd}\n\n"
            "打开 Windows 终端（CMD / PowerShell）粘贴运行即可注册系统级凌晨无人值守定时备份（关掉软件窗口也能自动跑）。\n"
            "如需取消，运行：schtasks /Delete /TN \"GoogleSheetAutoBackup\" /F",
        )

    def _copy_mac_launchd(self):
        self._save_config()
        plist = generate_macos_launchd_plist(self._collect_schedule_cfg())
        QApplication.clipboard().setText(plist)
        QMessageBox.information(
            self,
            "已复制 macOS launchd 配置",
            "已将标准 launchd plist 配置复制到剪贴板！\n\n"
            "在 Mac 上保存为：\n~/Library/LaunchAgents/com.googlesheet.backuptool.plist\n\n"
            "然后终端执行加载：\nlaunchctl load ~/Library/LaunchAgents/com.googlesheet.backuptool.plist",
        )

    def _check_in_app_schedule(self):
        if self.worker and self.worker.isRunning():
            return
        sched = self.config.get("schedule", {})
        if not is_schedule_due(sched):
            return
        cred = self.edit_cred.text().strip()
        urls = [u for u in sched.get("urls", []) if extract_spreadsheet_id(u)]
        if not cred or not os.path.exists(cred) or not urls:
            return
        # 立即标记本分钟已触发，防止 30 秒后重复触发
        sched["last_run_slot"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        self.config["schedule"] = sched
        self._save_config()
        self._append_log(f"⏰ [软件内定时触发] 到点自动开始备份 {len(urls)} 个表格...")
        self._launch_scheduled_worker(cred, urls, sched, allow_interactive=False)

    def _launch_scheduled_worker(self, cred, urls, sched, allow_interactive=True):
        self._set_busy(True)
        self._start_timer()
        params = {
            "cred_file": cred,
            "urls": urls,
            "folder_url": sched.get("folder_url", ""),
            "delete_from_master": False,
            "freeze_master_summary": True,
            "inherit_permissions": sched.get("inherit_permissions", True),
            "auto_resume": True,
            "allow_interactive_oauth": allow_interactive,
        }
        self.worker = WorkerThread("scheduled_run", params)
        self.worker.progress_signal.connect(self._update_progress)
        self.worker.log_signal.connect(self._append_log)
        self.worker.oauth_url_signal.connect(self._show_oauth_dialog)
        self.worker.finished_signal.connect(self._on_backup_done)
        self.worker.start()

    # ── 凭据相关事件 ─────────────────────────────────────────
    def _browse_cred(self):
        cur = self.edit_cred.text().strip()
        if cur and os.path.exists(os.path.dirname(cur)):
            start_dir = os.path.dirname(cur)
        else:
            dl_dir = os.path.join(os.path.expanduser("~"), "Downloads")
            if sys.platform == "darwin" or ".app/Contents/" in BASE_DIR.replace("\\", "/"):
                start_dir = dl_dir if os.path.isdir(dl_dir) else os.path.expanduser("~")
            else:
                start_dir = dl_dir if os.path.isdir(dl_dir) else BASE_DIR
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 Google 授权凭据文件", start_dir, "JSON 文件 (*.json);;所有文件 (*.*)"
        )
        if path:
            self.edit_cred.setText(path)
            self._save_config()

    def _refresh_cred_info(self, path):
        cred_type, info = inspect_credential_file(path)
        if cred_type == "service_account":
            self.lbl_cred_info.setText(f"✅ 服务账号 | {info}")
            self.lbl_cred_info.setStyleSheet("color:#1e8e3e;font-weight:bold;font-size:12px;")
            self.btn_copy_email.setProperty("email", info)
            self.btn_copy_email.setVisible(True)
            self.btn_reauth.setVisible(False)
        elif cred_type == "oauth_client":
            has_tok = has_oauth_token(path)
            self.lbl_cred_info.setText(
                f"✅ OAuth 客户端 | {info[:16]}... | "
                f"{'🟢 已加密缓存授权' if has_tok else '⚠️ 未授权，读取时将弹出浏览器'}"
            )
            self.lbl_cred_info.setStyleSheet("color:#1a73e8;font-weight:bold;font-size:12px;")
            self.btn_copy_email.setVisible(False)
            self.btn_reauth.setVisible(True)
            self.btn_reauth.setText("🔑 重新验证授权" if has_tok else "🔑 去浏览器授权")
        elif cred_type == "error":
            self.lbl_cred_info.setText(f"❌ 凭据读取错误: {info}")
            self.lbl_cred_info.setStyleSheet("color:#d93025;font-size:12px;")
            self.btn_copy_email.setVisible(False)
            self.btn_reauth.setVisible(False)
        else:
            self.lbl_cred_info.setText("⚠️ 未选择凭据文件，请点击【📁 浏览选择...】")
            self.lbl_cred_info.setStyleSheet("color:#d93025;font-size:12px;")
            self.btn_copy_email.setVisible(False)
            self.btn_reauth.setVisible(False)

    def _on_reauth(self):
        path = self.edit_cred.text().strip()
        if not path or not os.path.exists(path):
            return
        try:
            removed = delete_oauth_token(path)
        except Exception as e:
            QMessageBox.warning(self, "失败", f"无法删除旧授权: {e}")
            return
        if removed:
            QMessageBox.information(self, "已清除", "旧授权已清除！\n点击【🔄 读取工作表】将重新弹出浏览器授权。")
        else:
            QMessageBox.information(self, "提示", "尚无缓存授权，点击【🔄 读取工作表】将弹出浏览器。")
        self._refresh_cred_info(path)

    def _copy_email(self):
        email = self.btn_copy_email.property("email")
        if email:
            QApplication.clipboard().setText(email)
            QMessageBox.information(
                self,
                "已复制",
                f"服务账号邮箱已复制：\n\n{email}\n\n"
                "请打开您的 Google 表格，点击右上角【共享】，粘贴此邮箱并设为【编辑者】。",
            )

    def _show_oauth_dialog(self, url):
        if self.worker:
            self.oauth_dialog = OAuthWaitDialog(url, self.worker.cancel_oauth_event, self)
            self.oauth_dialog.show()

    def _refresh_checkpoint_banner(self):
        ckpt = self._current_checkpoint
        if ckpt and ckpt.get("backup_ss_id"):
            done_cnt = len(ckpt.get("copied") or {})
            tot = len(ckpt.get("selected_titles") or [])
            upd = ckpt.get("updated_at", "")
            self.lbl_ckpt_banner.setText(
                f"🔄 检测到上次未完成备份断点（{upd}，已完成 {done_cnt}/{tot} 张工作表），开始备份时可一键续传！"
            )
            self.lbl_ckpt_banner.setVisible(True)
            self.btn_clear_ckpt.setVisible(True)
        else:
            self.lbl_ckpt_banner.setVisible(False)
            self.btn_clear_ckpt.setVisible(False)

    def _clear_current_checkpoint(self):
        if self._loaded_sheet_id:
            clear_checkpoint(self._loaded_sheet_id)
        self._current_checkpoint = None
        self._refresh_checkpoint_banner()

    # ── 读取工作表事件 ────────────────────────────────────────
    def _on_load(self):
        cred = self.edit_cred.text().strip()
        url = self.edit_url.text().strip()
        if not cred or not os.path.exists(cred):
            QMessageBox.warning(self, "提示", "请先选择授权凭据文件！")
            return
        if not url:
            QMessageBox.warning(self, "提示", "请填入母表链接或 ID！")
            return
        self._save_config()
        self._set_busy(True)
        self.lbl_status.setText("正在连接 Google API 读取工作表列表...")
        self.progress_bar.setValue(10)
        self.worker = WorkerThread("fetch_sheets", {"cred_file": cred, "sheet_url": url})
        self.worker.progress_signal.connect(self._update_progress)
        self.worker.oauth_url_signal.connect(self._show_oauth_dialog)
        self.worker.finished_signal.connect(self._on_fetch_done)
        self.worker.start()

    def _on_fetch_done(self, success, result, _task):
        self._close_oauth_dialog()
        self._set_busy(False)
        if not success:
            QMessageBox.critical(self, "读取失败", result)
            self.lbl_status.setText("读取失败")
            self.progress_bar.setValue(0)
            return
        data = json.loads(result)
        self._loaded_sheet_id = data.get("sheet_id", "")
        self.all_sheets = data.get("sheets", [])
        self._current_checkpoint = data.get("checkpoint")
        self.config["master_title"] = data.get("title", "备份文档")
        self._update_name_preview()
        self._refresh_checkpoint_banner()

        while self.pattern_layout.count():
            item = self.pattern_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        for pat in data.get("patterns", []):
            name, cnt = pat["name"], pat["count"]
            label = f"🔢 纯数字 ({cnt})" if name == "纯数字" else f"🏷️ {name} ({cnt})"
            btn = QPushButton(label)
            btn.setStyleSheet("background:white;border:1px solid #aecbfa;border-radius:10px;padding:2px 8px;color:#1a73e8;")
            btn.clicked.connect(lambda _, c=name: self._select_by_cat(c))
            self.pattern_layout.addWidget(btn)
        self.pattern_layout.addStretch()

        self.table.setRowCount(len(self.all_sheets))
        prev_titles = set((self._current_checkpoint or {}).get("selected_titles") or [])
        for r, s in enumerate(self.all_sheets):
            chk = QCheckBox()
            if s.get("is_log"):
                chk.setEnabled(False)
                chk.setToolTip("系统索引表已保护")
            elif s["title"] in prev_titles:
                chk.setChecked(True)
            chk.stateChanged.connect(self._update_sel_count)
            cw = QWidget()
            hc = QHBoxLayout(cw)
            hc.addWidget(chk)
            hc.setAlignment(Qt.AlignmentFlag.AlignCenter)
            hc.setContentsMargins(0, 0, 0, 0)
            self.table.setCellWidget(r, 0, cw)

            idx_item = QTableWidgetItem(str(s["index"]))
            idx_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(r, 1, idx_item)

            t_str = s["title"] + (" (系统索引表)" if s.get("is_log") else "")
            t_item = QTableWidgetItem(t_str)
            if s.get("is_log"):
                t_item.setForeground(QColor("#b06000"))
            self.table.setItem(r, 2, t_item)

            c_item = QTableWidgetItem(s.get("category", "其他"))
            c_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(r, 3, c_item)

        self._update_sel_count()

    # ── 表格操作 ──────────────────────────────────────────────
    def _on_url_changed(self, text):
        if self._loaded_sheet_id and extract_spreadsheet_id(text) != self._loaded_sheet_id:
            self._loaded_sheet_id = ""
            self._current_checkpoint = None
            self.all_sheets = []
            self.table.setRowCount(0)
            self._refresh_checkpoint_banner()
            while self.pattern_layout.count():
                item = self.pattern_layout.takeAt(0)
                if item.widget():
                    item.widget().deleteLater()
            self.lbl_sel_count.setText("已选: 0 个（链接已变更，请重新读取）")

    def _get_chk(self, row):
        w = self.table.cellWidget(row, 0)
        return w.findChild(QCheckBox) if w else None

    def _update_sel_count(self):
        cnt = sum(1 for r in range(self.table.rowCount()) if self._get_chk(r) and self._get_chk(r).isChecked())
        self.lbl_sel_count.setText(f"已选: {cnt} 个")

    def _select_by_cat(self, cat):
        for r in range(self.table.rowCount()):
            chk = self._get_chk(r)
            if chk and chk.isEnabled():
                ci = self.table.item(r, 3)
                if ci and ci.text() == cat:
                    chk.setChecked(True)
        self._update_sel_count()

    def _select_half(self, which):
        valid = [r for r in range(self.table.rowCount()) if self._get_chk(r) and self._get_chk(r).isEnabled()]
        half = len(valid) // 2
        for i, r in enumerate(valid):
            self._get_chk(r).setChecked(i < half if which == "first" else i >= half)
        self._update_sel_count()

    def _toggle_all(self, state):
        for r in range(self.table.rowCount()):
            chk = self._get_chk(r)
            if chk and chk.isEnabled():
                chk.setChecked(state)
        self._update_sel_count()

    def _filter_table(self, q):
        q = q.lower().strip()
        for r in range(self.table.rowCount()):
            ti = self.table.item(r, 2)
            self.table.setRowHidden(r, bool(q) and ti and q not in ti.text().lower())

    def _update_name_preview(self, *_):
        d = datetime.datetime.now().strftime("%y%m%d")
        mt = self.config.get("master_title", "原表名")
        self.lbl_prev1.setText(f"→ 完成后：{mt} - {d}-ok")
        custom = self.edit_custom_name.text().strip()
        if custom:
            self.lbl_prev2.setText(f"→ 完成后：{custom} - {d}-ok")
            self.lbl_prev2.setStyleSheet("color:#1e8e3e;font-size:11px;")
        else:
            self.lbl_prev2.setText("← 请在此输入名称")
            self.lbl_prev2.setStyleSheet("color:#d93025;font-size:11px;")

    # ── 开始备份（集成预检弹窗 + 断点续传）──────────────────
    def on_start(self):
        idx = self.tabs.currentIndex()
        if idx == 0:
            self._start_single()
        elif idx == 1:
            self._start_batch()
        else:
            self._start_schedule_now()

    def _start_single(self):
        cred = self.edit_cred.text().strip()
        if not cred or not os.path.exists(cred):
            QMessageBox.warning(self, "提示", "请先选择授权凭据文件！")
            return

        current_sheet_id = extract_spreadsheet_id(self.edit_url.text().strip())
        if not self._loaded_sheet_id or current_sheet_id != self._loaded_sheet_id:
            QMessageBox.warning(self, "提示", "母表链接已变更或尚未读取，请先点击【🔄 读取工作表】重新加载！")
            return

        raw_folder = self.edit_folder.text().strip()
        if raw_folder and not extract_folder_id(raw_folder):
            QMessageBox.warning(self, "提示", "目标文件夹链接或 ID 格式无效！\n请粘贴 Google Drive 文件夹链接（含 /folders/...）或留空存放在根目录。")
            return

        selected_items = [
            {"id": self.all_sheets[r]["id"], "title": self.all_sheets[r]["title"]}
            for r in range(self.table.rowCount())
            if self._get_chk(r) and self._get_chk(r).isChecked()
        ]
        selected = [item["title"] for item in selected_items]
        if not selected_items:
            QMessageBox.warning(self, "提示", "请至少勾选一个工作表！")
            return

        del_m = self.chk_delete.isChecked()
        if del_m and len(selected) >= len(self.all_sheets):
            QMessageBox.warning(self, "提示", "母表必须保留至少 1 个 Sheet！")
            return

        d = datetime.datetime.now().strftime("%y%m%d")
        if self.radio_custom.isChecked():
            custom = self.edit_custom_name.text().strip()
            if not custom:
                QMessageBox.warning(self, "提示", "已选择自定义名称，请先填写！")
                return
            bname = f"{custom} - {d}"
        else:
            bname = f"{self.config.get('master_title', '备份文档')} - {d}"

        ckpt = load_checkpoint(self._loaded_sheet_id)
        resume_done = len([t for t in selected if ckpt and t in (ckpt.get("copied") or {})])
        plan = estimate_backup_plan(
            sheet_count=len(selected),
            total_sheets=len(self.all_sheets),
            delete_from_master=del_m,
            inherit_permissions=self.chk_inherit_perms.isChecked(),
            resume_done_count=resume_done,
        )
        dlg = PreflightDialog(
            title_text=f"单表归档预检：{self.config.get('master_title', '母表')}",
            backup_name=bname,
            plan=plan,
            freeze_ref=self.chk_freeze.isChecked(),
            inherit_perms=self.chk_inherit_perms.isChecked(),
            checkpoint=ckpt,
            parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return

        use_ckpt = ckpt if dlg.use_resume else None
        if ckpt and not dlg.use_resume:
            clear_checkpoint(self._loaded_sheet_id)

        self._save_config()
        self._set_busy(True)
        self._start_timer()
        self.batch_log.clear()

        params = {
            "cred_file": cred,
            "sheet_id": self._loaded_sheet_id,
            "sheet_url": self.edit_url.text().strip(),
            "folder_url": raw_folder,
            "selected_items": selected_items,
            "selected_titles": selected,
            "delete_from_master": del_m,
            "freeze_master_summary": self.chk_freeze.isChecked(),
            "inherit_permissions": self.chk_inherit_perms.isChecked(),
            "backup_name": bname,
            "resume_checkpoint": use_ckpt,
        }
        self.worker = WorkerThread("execute_backup", params)
        self.worker.progress_signal.connect(self._update_progress)
        self.worker.log_signal.connect(self._append_log)
        self.worker.oauth_url_signal.connect(self._show_oauth_dialog)
        self.worker.finished_signal.connect(self._on_backup_done)
        self.worker.start()

    def _start_batch(self):
        cred = self.edit_cred.text().strip()
        if not cred or not os.path.exists(cred):
            QMessageBox.warning(self, "提示", "请先选择授权凭据文件！")
            return

        raw = self.edit_batch_urls.toPlainText().strip()
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        urls = [line for line in lines if extract_spreadsheet_id(line)]
        invalid_lines = [line for line in lines if not extract_spreadsheet_id(line)]
        if not urls:
            QMessageBox.warning(self, "提示", "请粘贴至少一条有效的 Google Sheets 链接或表格 ID！")
            return
        if invalid_lines:
            ans = QMessageBox.question(
                self,
                "发现无效行",
                f"检测到 {len(invalid_lines)} 行无法识别的链接/ID（将被自动跳过）：\n"
                + "\n".join(invalid_lines[:5])
                + f"\n\n其余 {len(urls)} 个有效表格是否继续备份？",
            )
            if ans != QMessageBox.StandardButton.Yes:
                return

        raw_batch_folder = self.edit_batch_folder.text().strip()
        if raw_batch_folder and not extract_folder_id(raw_batch_folder):
            QMessageBox.warning(self, "提示", "目标文件夹链接或 ID 格式无效！\n请粘贴 Google Drive 文件夹链接（含 /folders/...）或留空存放在根目录。")
            return

        batch_del = self.chk_batch_delete.isChecked()
        del_warn = (
            "\n⚠️ 安全提醒：已勾选【从各母表清理】，请确认当前无人正在编辑这些母表，"
            "避免并发写入导致新增数据丢失！\n"
        ) if batch_del else ""
        msg = (
            f"🔍 批量备份预检确认：\n\n"
            f"• 待备份表格数：{len(urls)} 个（将全量归档并保留真实数字/日期类型）\n"
            f"• 断点续传：自动开启（遇中断下次可自动续传）\n"
            f"• 从各母表清理：{'是（高危）' if batch_del else '否（仅备份）'}\n"
            f"• 继承原文档权限：{'开启 (静默同步)' if self.chk_batch_inherit_perms.isChecked() else '关闭'}\n"
            f"• 目标文件夹：{raw_batch_folder or '根目录'}\n"
            f"{del_warn}\n"
            "确认开始批量备份？"
        )
        if QMessageBox.question(self, "批量备份预检确认", msg) != QMessageBox.StandardButton.Yes:
            return

        self._save_config()
        self._set_busy(True)
        self._start_timer()
        self.batch_log.clear()
        self._append_log(f"开始批量备份 {len(urls)} 个表格...")

        params = {
            "cred_file": cred,
            "urls": urls,
            "folder_url": raw_batch_folder,
            "delete_from_master": batch_del,
            "freeze_master_summary": self.chk_batch_freeze.isChecked(),
            "inherit_permissions": self.chk_batch_inherit_perms.isChecked(),
            "auto_resume": True,
        }
        self.worker = WorkerThread("batch_multi", params)
        self.worker.progress_signal.connect(self._update_progress)
        self.worker.log_signal.connect(self._append_log)
        self.worker.oauth_url_signal.connect(self._show_oauth_dialog)
        self.worker.finished_signal.connect(self._on_backup_done)
        self.worker.start()

    def _start_schedule_now(self):
        cred = self.edit_cred.text().strip()
        if not cred or not os.path.exists(cred):
            QMessageBox.warning(self, "提示", "请先选择授权凭据文件！")
            return
        sched = self._collect_schedule_cfg()
        urls = [u for u in sched["urls"] if extract_spreadsheet_id(u)]
        if not urls:
            QMessageBox.warning(self, "提示", "请先在定时备份列表中填写至少一条有效的 Google Sheets 链接或 ID！")
            return
        if sched["folder_url"] and not extract_folder_id(sched["folder_url"]):
            QMessageBox.warning(self, "提示", "定时备份目标文件夹链接或 ID 格式无效！")
            return
        self._save_config()
        self.batch_log.clear()
        self._append_log(f"▶️ 手动试跑定时备份任务，共 {len(urls)} 个表格...")
        self._launch_scheduled_worker(cred, urls, sched, allow_interactive=True)

    def _on_backup_done(self, success, msg, task_type):
        self._close_oauth_dialog()
        self._set_busy(False)
        self._stop_timer()
        if task_type == "scheduled_run":
            sched = self.config.get("schedule", {})
            sched["last_run_slot"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
            sched["last_run_status"] = "成功" if success else "失败"
            self.config["schedule"] = sched
            self._save_config()
            self._update_schedule_preview()
        if success:
            self._append_log("🎉 任务执行完成。")
            QMessageBox.information(self, "处理完成", msg)
            if task_type == "execute_backup":
                self._current_checkpoint = None
                self._refresh_checkpoint_banner()
                self._on_load()
        else:
            self._append_log(f"❌ 任务执行失败: {msg}")
            if task_type == "execute_backup" and self._loaded_sheet_id:
                self._current_checkpoint = load_checkpoint(self._loaded_sheet_id)
                self._refresh_checkpoint_banner()
            QMessageBox.critical(self, "执行失败", f"处理出错:\n{msg}")

    # ── 工具方法 ─────────────────────────────────────────────
    def _set_busy(self, busy):
        self.btn_load.setEnabled(not busy)
        self.btn_run.setEnabled(not busy)

    def _update_progress(self, val, text):
        if val >= 0:
            self.progress_bar.setValue(val)
        self.lbl_status.setText(text)

    def _append_log(self, text):
        self.batch_log.append(text)
        append_log_file(text)

    def _close_oauth_dialog(self):
        if self.oauth_dialog:
            try:
                self.oauth_dialog.accept()
            except Exception:
                pass
            self.oauth_dialog = None

    def _start_timer(self):
        self._t_start = time.time()
        self.lbl_elapsed.setText("⏱ 00:00")
        self._timer.start(1000)

    def _stop_timer(self):
        self._timer.stop()

    def _tick_elapsed(self):
        if self._t_start:
            s = int(time.time() - self._t_start)
            self.lbl_elapsed.setText(f"⏱ {s // 60:02d}:{s % 60:02d}")

    def closeEvent(self, event):
        if self.worker and self.worker.isRunning():
            ans = QMessageBox.warning(
                self,
                "任务正在运行",
                "当前正在执行 Google 表格任务，强行关闭可能导致备份中断（已复制的工作表将保留断点进度）！\n确定要退出程序吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.worker.cancel_oauth_event.set()
            self.worker.requestInterruption()
            self.worker.wait(2000)
        event.accept()
