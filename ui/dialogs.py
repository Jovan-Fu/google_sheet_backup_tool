# -*- coding: utf-8 -*-
"""弹窗组件：OAuth 强制置顶授权弹窗 & 备份前预检确认弹窗"""

import html

from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)


class OAuthWaitDialog(QDialog):
    def __init__(self, auth_url, cancel_event, parent=None):
        super().__init__(parent)
        self.auth_url = auth_url
        self.cancel_event = cancel_event
        self.setWindowTitle("⚠️ 需要完成 Google 账号登录授权")
        self.setFixedSize(560, 260)
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)

        t = QLabel("🌐 请在浏览器中完成 Google 账号登录与授权")
        t.setStyleSheet("font-size: 14px; font-weight: bold; color: #1a73e8;")
        lay.addWidget(t)

        d = QLabel(
            "系统已自动为您打开浏览器授权页面。\n"
            "若浏览器未自动弹出，请点击下方【🌐 手动打开浏览器】或【📋 复制授权网址】在浏览器中粘贴打开。\n"
            "在网页点击【允许】后，本窗口将自动关闭并完成连接！"
        )
        d.setWordWrap(True)
        d.setStyleSheet("color: #3c4043; font-size: 12px;")
        lay.addWidget(d)

        h1 = QHBoxLayout()
        b_open = QPushButton("🌐 手动打开浏览器授权页")
        b_open.setStyleSheet("background:#1a73e8;color:white;font-weight:bold;padding:7px 16px;font-size:13px;")
        b_open.clicked.connect(self.open_browser)
        h1.addWidget(b_open)
        b_copy = QPushButton("📋 复制授权网址")
        b_copy.setStyleSheet("padding:7px 14px;font-size:13px;")
        b_copy.clicked.connect(self.copy_url)
        h1.addWidget(b_copy)
        lay.addLayout(h1)

        h2 = QHBoxLayout()
        self.lbl_url = QLabel("授权地址将在浏览器中打开...")
        self.lbl_url.setStyleSheet("color:#888;font-size:10px;")
        self.lbl_url.setWordWrap(True)
        h2.addWidget(self.lbl_url)
        b_cancel = QPushButton("✖ 取消授权")
        b_cancel.setStyleSheet("color:#d93025;padding:4px 12px;")
        b_cancel.clicked.connect(self.reject)
        h2.addWidget(b_cancel)
        lay.addLayout(h2)

        self.open_browser()

    def showEvent(self, e):
        super().showEvent(e)
        self.raise_()
        self.activateWindow()

    def open_browser(self):
        if not str(self.auth_url).startswith("https://"):
            QMessageBox.warning(self, "安全提示", "授权地址协议无效，已拦截打开请求。")
            return
        short = self.auth_url[:80] + "..." if len(self.auth_url) > 80 else self.auth_url
        self.lbl_url.setText(f"🔗 {short}")
        QDesktopServices.openUrl(QUrl(self.auth_url))

    def copy_url(self):
        QApplication.clipboard().setText(self.auth_url)
        QMessageBox.information(self, "已复制", "授权网址已复制到剪贴板，请粘贴至 Chrome/Edge 浏览器中打开！")

    def reject(self):
        self.cancel_event.set()
        super().reject()


class PreflightDialog(QDialog):
    """备份前预检报告弹窗：展示待复制表数、预估 API 请求数、配额冷却次数、预计耗时与删母表风险提示"""

    def __init__(
        self,
        title_text,
        backup_name,
        plan,
        freeze_ref=True,
        inherit_perms=True,
        checkpoint=None,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle("🔍 备份前预检报告（确认后开始执行）")
        self.setMinimumWidth(520)
        self.use_resume = bool(checkpoint)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(10)

        hdr = QLabel(f"📋 {title_text}")
        hdr.setTextFormat(Qt.TextFormat.PlainText)
        hdr.setStyleSheet("font-size: 14px; font-weight: bold; color: #1a73e8;")
        lay.addWidget(hdr)

        safe_bname = html.escape(str(backup_name))
        cooldown_desc = (
            f"预计自动冷却 {plan['cooldown_count']} 次（每次约 62 秒以避开 Google 60次/分钟限流）"
            if plan["cooldown_count"] > 0
            else "无需冷却，全速一次完成"
        )
        lines = [
            f"• <b>目标备份文档：</b>{safe_bname}-ok",
            f"• <b>归档工作表数：</b>共 {plan['sheet_count']} 张"
            + (
                f"（断点已复制 {plan['resume_done_count']} 张，本次仅需补复制 <b>{plan['remaining_to_copy']}</b> 张）"
                if plan["resume_done_count"] > 0
                else ""
            ),
            f"• <b>预估 API 请求：</b>约 {plan['est_write_requests']} 次写请求 / {plan['est_read_requests']} 次读请求",
            f"• <b>配额限速预估：</b>{cooldown_desc}",
            f"• <b>预计总耗时：</b>约 <b>{plan['est_time_text']}</b>",
            f"• <b>固化模式：</b>UNFORMATTED_VALUE（0 残留公式，保留真实数字/日期/复选框类型）",
            f"• <b>共享权限继承：</b>{'开启（静默同步，不发通知邮件）' if inherit_perms else '关闭'}",
        ]
        info_lbl = QLabel("<br>".join(lines))
        info_lbl.setWordWrap(True)
        info_lbl.setStyleSheet(
            "background:#f8f9fa; border:1px solid #dadce0; border-radius:6px; "
            "padding:12px; color:#202124; line-height:1.5;"
        )
        lay.addWidget(info_lbl)

        self.chk_resume = None
        if checkpoint:
            done_cnt = len(checkpoint.get("copied") or {})
            upd = checkpoint.get("updated_at", "")
            self.chk_resume = QCheckBox(
                f"🔄 启用断点续传：接着上次中断进度继续（上次时间 {upd}，已复制 {done_cnt} 张；取消勾选则新建文档重头备份）"
            )
            self.chk_resume.setChecked(True)
            self.chk_resume.setStyleSheet("color:#1a73e8; font-weight:bold;")
            lay.addWidget(self.chk_resume)

        if plan["delete_from_master"]:
            rem_txt = (
                f"原母表将仅留存 <b>{plan['remaining_master_sheets']}</b> 个工作表"
                if plan["remaining_master_sheets"] is not None
                else "原母表已备份工作表将被清理"
            )
            warn = QLabel(
                f"⚠️ <b>高危操作提醒（已勾选从母表删除）：</b><br>"
                f"备份并校验 100% 一致后，将从原母表永久删除 <b>{plan['sheet_count']}</b> 个工作表（{rem_txt}）。<br>"
                f"防 #REF! 保护：<b>{'开启（原子固化留存汇总表）' if freeze_ref else '关闭'}</b>。<br>"
                f"请确认当前无人正在编辑母表，避免并发修改导致中止或冲突！"
            )
            warn.setWordWrap(True)
            warn.setStyleSheet(
                "background:#fce8e6; border:1px solid #f28b82; border-radius:6px; "
                "padding:10px; color:#a50e0e;"
            )
            lay.addWidget(warn)

        btns = QHBoxLayout()
        btns.addStretch()
        b_cancel = QPushButton("✖ 返回修改")
        b_cancel.setStyleSheet("padding:7px 16px;")
        b_cancel.clicked.connect(self.reject)
        btns.addWidget(b_cancel)

        b_ok = QPushButton("🚀 确认无误，开始执行")
        b_ok.setStyleSheet(
            "background:#1e8e3e; color:white; font-weight:bold; padding:7px 20px; border-radius:4px;"
        )
        b_ok.clicked.connect(self._on_accept)
        btns.addWidget(b_ok)
        lay.addLayout(btns)

    def _on_accept(self):
        if self.chk_resume is not None:
            self.use_resume = self.chk_resume.isChecked()
        self.accept()
