# -*- coding: utf-8 -*-
"""仓库内自动化单元测试套件（供本地与 GitHub Actions CI 自动执行）"""

import ast
import datetime
import os
import re
import sys
import tempfile
import types
import unittest

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from core import checkpoint, paths, scheduler, security, sheets_engine  # noqa: E402


class CoreAndSecurityTests(unittest.TestCase):
    def test_01_ast_and_security_invariants(self):
        """确保全部源码语法正确，不含危险公式拼接、裸 http 替换或危险动态执行"""
        for root, dirs, files in os.walk(PROJECT_DIR):
            dirs[:] = [d for d in dirs if d not in ("dist", "build", "__pycache__", ".git", ".venv", ".venv_build")]
            for fn in files:
                if not fn.endswith(".py"):
                    continue
                fp = os.path.join(root, fn)
                with open(fp, "r", encoding="utf-8") as f:
                    src = f.read()
                ast.parse(src, filename=fp)
                if os.path.basename(fp) != "test_core.py":
                    self.assertNotIn("=HYPERLINK(", src, f"{fn} 不应使用易受区域与注入影响的 HYPERLINK 公式")
                    self.assertNotIn('.replace("http", "https")', src, f"{fn} 不应无限制替换全部 http")
                    self.assertNotIn("shell=True", src, f"{fn} 严禁使用 shell=True")
                    self.assertNotIn("pickle.load", src, f"{fn} 严禁不安全反序列化")

    def test_02_id_extraction_validation(self):
        fake_sheet_id = "1FakeSheetIdForUnitTest1234567890"
        fake_folder_id = "1FakeFolderIdForUnitTest123456789"
        self.assertEqual(
            paths.extract_spreadsheet_id(
                f"https://docs.google.com/spreadsheets/d/{fake_sheet_id}/edit?gid=0"
            ),
            fake_sheet_id,
        )
        self.assertEqual(
            paths.extract_spreadsheet_id(f"https://drive.google.com/drive/folders/{fake_folder_id}"),
            "",
        )
        self.assertEqual(
            paths.extract_folder_id(f"https://drive.google.com/drive/u/0/folders/{fake_folder_id}"),
            fake_folder_id,
        )
        self.assertEqual(
            paths.extract_folder_id(f"https://docs.google.com/spreadsheets/d/{fake_sheet_id}/edit"),
            "",
        )

    def test_03_encryption_and_log_file_persistence(self):
        payload = '{"token": "dummy_access_token_中文测试", "refresh_token": "dummy_refresh_token"}'.encode("utf-8")
        with tempfile.TemporaryDirectory() as td:
            old_la = os.environ.get("LOCALAPPDATA")
            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["LOCALAPPDATA"] = td
            os.environ["XDG_CONFIG_HOME"] = td
            try:
                enc = security.dpapi_protect(payload)
                self.assertNotEqual(enc, payload)
                self.assertEqual(security.dpapi_unprotect(enc), payload)

                fernet = security._get_posix_fernet()
                self.assertIsNotNone(fernet)
                self.assertEqual(fernet.decrypt(fernet.encrypt(payload)), payload)

                log_path = security.append_log_file("测试日志持久化写入")
                self.assertTrue(os.path.exists(log_path))
                with open(log_path, "r", encoding="utf-8") as f:
                    self.assertIn("测试日志持久化写入", f.read())
            finally:
                if old_la is None:
                    os.environ.pop("LOCALAPPDATA", None)
                else:
                    os.environ["LOCALAPPDATA"] = old_la
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

    def test_04_checkpoint_save_load_clear_and_path_traversal_guard(self):
        with tempfile.TemporaryDirectory() as td:
            old_la = os.environ.get("LOCALAPPDATA")
            old_xdg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["LOCALAPPDATA"] = td
            os.environ["XDG_CONFIG_HOME"] = td
            try:
                # 即使传入恶意路径穿越字符串，也必须被哈希隔离在 checkpoints 目录内
                malicious_id = "../../etc/passwd\\..\\..\\evil"
                p = checkpoint.save_checkpoint(malicious_id, {
                    "backup_ss_id": "backup_abc1234567890",
                    "backup_name": "测试备份",
                    "copied": {"Sheet1": 101, "Sheet2": 102},
                    "selected_titles": ["Sheet1", "Sheet2", "Sheet3"],
                })
                self.assertTrue(os.path.abspath(p).startswith(os.path.abspath(td)))
                loaded = checkpoint.load_checkpoint(malicious_id)
                self.assertIsNotNone(loaded)
                self.assertEqual(loaded["backup_ss_id"], "backup_abc1234567890")
                self.assertEqual(len(loaded["copied"]), 2)
                self.assertTrue(checkpoint.clear_checkpoint(malicious_id))
                self.assertIsNone(checkpoint.load_checkpoint(malicious_id))
            finally:
                if old_la is None:
                    os.environ.pop("LOCALAPPDATA", None)
                else:
                    os.environ["LOCALAPPDATA"] = old_la
                if old_xdg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg

    def test_05_preflight_plan_estimation(self):
        plan_small = sheets_engine.estimate_backup_plan(sheet_count=10, total_sheets=15, delete_from_master=False)
        self.assertEqual(plan_small["cooldown_count"], 0)
        self.assertEqual(plan_small["remaining_master_sheets"], 15)

        plan_big = sheets_engine.estimate_backup_plan(
            sheet_count=80, total_sheets=85, delete_from_master=True, resume_done_count=20
        )
        self.assertEqual(plan_big["remaining_to_copy"], 60)
        self.assertEqual(plan_big["remaining_master_sheets"], 5)
        self.assertGreaterEqual(plan_big["cooldown_count"], 1)

    def test_06_unformatted_value_type_fidelity_hash(self):
        # 布尔 True 与整数 1 必须严格区分；整数 100 与浮点 100.0 应视为一致；CRLF 与 LF 应一致
        h_bool = sheets_engine.SheetsEngine._hash_sheet_values([[True, 100.0, 46381, "第一行\r\n第二行", ""], []])
        h_int = sheets_engine.SheetsEngine._hash_sheet_values([[True, 100, 46381, "第一行\n第二行"]])
        h_wrong = sheets_engine.SheetsEngine._hash_sheet_values([[1, 100, 46381, "第一行\n第二行"]])
        self.assertEqual(h_bool, h_int)
        self.assertNotEqual(h_bool, h_wrong)

    def test_07_sliding_window_60_writes_quota_pacer(self):
        logs = []
        eng = sheets_engine.SheetsEngine(on_log=logs.append)
        fake_clock = {"t": 1000.0, "slept": 0.0}
        orig_mono = sheets_engine.time.monotonic
        orig_sleep = sheets_engine.time.sleep

        def _mono():
            return fake_clock["t"]

        def _sleep(dt):
            fake_clock["t"] += dt
            fake_clock["slept"] += dt

        sheets_engine.time.monotonic = _mono
        sheets_engine.time.sleep = _sleep
        try:
            for i in range(65):
                eng._call_with_retry(lambda: "ok", f"复制表{i+1}", is_write=True)
            self.assertGreaterEqual(fake_clock["slept"], 62.0)
            self.assertTrue(any("智能配额保护" in m for m in logs))
        finally:
            sheets_engine.time.monotonic = orig_mono
            sheets_engine.time.sleep = orig_sleep

    def test_08_dual_backup_log_and_auto_unhide(self):
        eng = sheets_engine.SheetsEngine()

        class _FakeSS:
            def __init__(self, title, url, hidden_log=False):
                self.title = title
                self.url = url
                self._ws = [types.SimpleNamespace(id=1, title="数据1", _properties={})]
                if hidden_log:
                    self._ws.append(types.SimpleNamespace(id=88, title="备份记录", _properties={"hidden": True}))
                self.batches = []
                self.added = 0

            def worksheets(self):
                return list(self._ws)

            def add_worksheet(self, title, rows, cols):
                self.added += 1
                w = types.SimpleNamespace(id=999, title=title, _properties={})
                self._ws.append(w)
                return w

            def batch_update(self, body):
                self.batches.append(body)

        master = _FakeSS("示例销售母表", "https://docs.google.com/spreadsheets/d/master1234567890", hidden_log=True)
        backup = _FakeSS("示例销售母表 - 261225-ok", "https://docs.google.com/spreadsheets/d/backup1234567890")
        st, pos = eng._append_backup_log_safe(
            master, backup, backup.url, backup.title,
            datetime.datetime(2026, 12, 25, 3, 0, 0), ["SheetA", "SheetB"], "母表保留原数据",
        )
        self.assertEqual(st, "both")
        self.assertIn("第 2 个标签页", pos)
        self.assertEqual(master.batches[0]["requests"][0]["updateSheetProperties"]["properties"]["hidden"], False)
        self.assertEqual(len(backup.batches[0]["requests"][0]["appendCells"]["rows"]), 2)

    def test_09_scheduler_next_run_and_commands(self):
        # 2026-12-25 是周五 (weekday=4)，设为每周日 (weekday=6) 03:00 -> 下次应为 2026-12-27 03:00
        now = datetime.datetime(2026, 12, 25, 14, 30, 0)
        cfg = {"enabled": True, "frequency": "weekly", "weekday": 6, "hour": 3, "minute": 0}
        nxt = scheduler.compute_next_run(cfg, now=now)
        self.assertEqual(nxt, datetime.datetime(2026, 12, 27, 3, 0, 0))
        self.assertFalse(scheduler.is_schedule_due(cfg, now=now))
        self.assertTrue(scheduler.is_schedule_due(cfg, now=datetime.datetime(2026, 12, 27, 3, 0, 10)))

        win_cmd = scheduler.generate_windows_schtasks_command(cfg)
        self.assertIn("/SC WEEKLY /D SUN /ST 03:00", win_cmd)
        self.assertIn("--run-scheduled", win_cmd)

        plist = scheduler.generate_macos_launchd_plist(cfg)
        self.assertIn("<key>Weekday</key><integer>0</integer>", plist)  # launchd Sunday=0
        self.assertIn("<string>--run-scheduled</string>", plist)

    def test_10_ui_headless_smoke(self):
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt6.QtWidgets import QApplication
        from ui.dialogs import PreflightDialog
        from ui.main_window import MainWindow, apply_cross_platform_theme, load_app_icon

        app = QApplication.instance() or QApplication([])
        apply_cross_platform_theme(app)
        self.assertFalse(load_app_icon().isNull())
        w = MainWindow()
        self.assertEqual(w.tabs.count(), 3)
        plan = sheets_engine.estimate_backup_plan(sheet_count=60, total_sheets=65, delete_from_master=True)
        dlg = PreflightDialog("测试预检", "测试表 - 261225", plan, parent=w)
        self.assertIsNotNone(dlg)
        dlg.close()
        w.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
