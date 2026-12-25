# -*- coding: utf-8 -*-
"""Google Sheets 核心归档引擎（无 PyQt 依赖，同时服务图形界面与 --run-scheduled 定时任务）"""

import collections
import datetime
import hashlib
import json
import math
import os
import re
import threading
import time
import urllib.parse
import wsgiref.simple_server

import gspread
from google_auth_oauthlib.flow import (
    InstalledAppFlow,
    _ExclusiveWSGIServer,
    _RedirectWSGIApp,
    _WSGIRequestHandler,
)

from core.checkpoint import clear_checkpoint, load_checkpoint, save_checkpoint
from core.paths import (
    BACKUP_LOG_SHEET_NAME,
    SCOPES,
    extract_folder_id,
    extract_spreadsheet_id,
    fmt_time,
    get_app_data_dir,
    get_config_file,
    inspect_credential_file,
    quote_sheet_title,
)
from core.security import append_log_file, load_oauth_token, save_oauth_token


def estimate_backup_plan(
    sheet_count,
    total_sheets=None,
    delete_from_master=False,
    inherit_permissions=True,
    resume_done_count=0,
):
    """预检估算：计算本次备份需复制的工作表数、预估 Google API 写请求数、冷却次数与预计耗时"""
    sheet_count = max(0, int(sheet_count))
    resume_done = max(0, min(sheet_count, int(resume_done_count)))
    remaining_copy = max(0, sheet_count - resume_done)

    write_batches = max(1, math.ceil(sheet_count / 40)) if sheet_count else 0
    create_calls = 0 if resume_done > 0 else 1
    est_writes = (
        create_calls
        + remaining_copy
        + 1  # 三合一清理空白表+重命名+清公式
        + write_batches
        + (1 if delete_from_master else 0)
        + 1  # 追加 -ok 标题
        + 3  # 双端【备份记录】写入
    )
    est_reads = (
        2  # 打开母表 + 读取工作表列表
        + max(1, math.ceil(sheet_count / 20))  # 批量读取源表
        + max(1, math.ceil(sheet_count / 20))  # 回读完整性校验
        + (max(1, math.ceil(sheet_count / 20)) if delete_from_master else 0)
        + (2 if inherit_permissions else 0)
    )
    limit = SheetsEngine.SHEETS_WRITE_LIMIT_PER_WINDOW
    cooldowns = max(0, (est_writes - 1) // limit)
    est_seconds = int(
        round(
            4
            + remaining_copy * 0.95
            + write_batches * 2.0
            + est_reads * 0.6
            + cooldowns * 62
        )
    )
    remaining_master = None
    if total_sheets is not None:
        remaining_master = max(0, int(total_sheets) - (sheet_count if delete_from_master else 0))

    return {
        "sheet_count": sheet_count,
        "resume_done_count": resume_done,
        "remaining_to_copy": remaining_copy,
        "est_write_requests": est_writes,
        "est_read_requests": est_reads,
        "cooldown_count": cooldowns,
        "est_seconds": est_seconds,
        "est_time_text": fmt_time(est_seconds),
        "delete_from_master": bool(delete_from_master),
        "remaining_master_sheets": remaining_master,
    }


class SheetsEngine:
    """高可靠 Google Sheets 批量归档、数据保真固化、断点续传与 60 次/分钟配额保护引擎"""

    SHEETS_WRITE_LIMIT_PER_WINDOW = 52
    SHEETS_WRITE_WINDOW_SECONDS = 62.0

    def __init__(
        self,
        on_progress=None,
        on_log=None,
        on_oauth_url=None,
        cancel_oauth_event=None,
        is_interrupted=None,
    ):
        self._on_progress = on_progress or (lambda pct, msg: None)
        self._on_log = on_log or (lambda msg: None)
        self._on_oauth_url = on_oauth_url or (lambda url: None)
        self.cancel_oauth_event = cancel_oauth_event or threading.Event()
        self._is_interrupted = is_interrupted or (lambda: False)
        self._write_timestamps = collections.deque()

    def _emit_progress(self, pct, msg):
        self._on_progress(pct, msg)

    def _emit_log(self, msg):
        self._on_log(msg)

    # ── 构建 gspread 客户端 ──────────────────────────────────
    def build_client(self, cred_path, allow_interactive_oauth=True):
        cred_type, info = inspect_credential_file(cred_path)
        if cred_type == "service_account":
            self._emit_progress(15, f"使用服务账号直连: {info[:20]}...")
            with open(cred_path, "r", encoding="utf-8-sig") as f:
                sa_info = json.load(f)
            return gspread.service_account_from_dict(sa_info)
        if cred_type == "oauth_client":
            creds = load_oauth_token(cred_path)
            if creds and creds.expired and creds.refresh_token:
                try:
                    from google.auth.transport.requests import Request
                    creds.refresh(Request())
                    save_oauth_token(cred_path, creds)
                except Exception:
                    creds = None
            if not creds or not creds.valid:
                if not allow_interactive_oauth:
                    raise RuntimeError(
                        "定时任务处于无界面后台模式，无法弹出浏览器登录。请先打开软件图形界面完成一次 Google 账号授权缓存！"
                    )
                with open(cred_path, "r", encoding="utf-8-sig") as f:
                    client_config = json.load(f)
                flow = InstalledAppFlow.from_client_config(client_config, SCOPES)
                creds = self.run_oauth_flow(flow)
                save_oauth_token(cred_path, creds)
            return gspread.authorize(creds)
        raise RuntimeError(f"不支持的授权凭据格式: {info}")

    def run_oauth_flow(self, flow, timeout_sec=300):
        self.cancel_oauth_event.clear()
        wsgi_app = _RedirectWSGIApp(
            "<html><head><meta charset='utf-8'></head>"
            "<body style='font-family:sans-serif;padding:24px;'>"
            "<h2>✅ Google 账号授权成功！</h2><p>您可以关闭此页面并返回归档工具继续操作。</p>"
            "</body></html>"
        )

        class _SilentHandler(_WSGIRequestHandler):
            def log_message(self, format, *args):
                pass

        local_server = wsgiref.simple_server.make_server(
            "localhost", 0, wsgi_app,
            server_class=_ExclusiveWSGIServer,
            handler_class=_SilentHandler,
        )
        try:
            flow.redirect_uri = f"http://localhost:{local_server.server_port}/"
            auth_url, _ = flow.authorization_url(prompt="consent", access_type="offline")
            self._on_oauth_url(auth_url)
            local_server.timeout = 1.0
            deadline = time.time() + timeout_sec
            callback_uri = None
            while not self.cancel_oauth_event.is_set():
                if time.time() >= deadline:
                    raise TimeoutError("等待浏览器登录授权超时（5分钟），请重试。")
                wsgi_app.last_request_uri = None
                local_server.handle_request()
                if wsgi_app.last_request_uri:
                    parsed = urllib.parse.urlsplit(wsgi_app.last_request_uri)
                    qs = urllib.parse.parse_qs(parsed.query)
                    if "code" in qs or "error" in qs:
                        callback_uri = wsgi_app.last_request_uri
                        break
            if self.cancel_oauth_event.is_set():
                raise RuntimeError("用户取消了 Google 账号授权。")
            auth_response = re.sub(r"^http://", "https://", callback_uri, count=1)
            flow.fetch_token(authorization_response=auth_response)
            return flow.credentials
        finally:
            local_server.server_close()

    # ── 配额限速与退避重试 ───────────────────────────────────
    @staticmethod
    def _is_retryable_error(err):
        if isinstance(err, gspread.exceptions.APIError):
            code = getattr(err, "code", None)
            if code is None and getattr(err, "response", None) is not None:
                code = getattr(err.response, "status_code", None)
            msg_low = str(err).lower()
            if code in (429, 500, 502, 503, 504):
                return True
            if code == 403 and any(k in msg_low for k in (
                "ratelimitexceeded", "userratelimitexceeded", "quota exceeded", "rate limit"
            )):
                return True
            return False
        msg_low = str(err).lower()
        if any(k in msg_low for k in (
            "429", "quota exceeded", "rate_limit_exceeded", "timed out",
            "timeout", "connection reset", "connection aborted", "temporarily unavailable",
            "502 bad gateway", "503 service unavailable", "504 gateway"
        )):
            return True
        return isinstance(err, (TimeoutError, ConnectionError))

    @staticmethod
    def _is_quota_429_error(err):
        if isinstance(err, gspread.exceptions.APIError):
            code = getattr(err, "code", None)
            if code is None and getattr(err, "response", None) is not None:
                code = getattr(err.response, "status_code", None)
            if code == 429:
                return True
        msg_low = str(err).lower()
        return any(k in msg_low for k in (
            "429", "quota exceeded", "ratelimitexceeded", "userratelimitexceeded", "rate_limit_exceeded"
        ))

    def _pace_write_quota(self, action_desc="写入操作"):
        """60 秒滑动窗口主动配额限速器：在触碰 Google 60次/分钟红线前主动平滑冷却"""
        while True:
            if self._is_interrupted():
                raise RuntimeError("任务已被中止。")
            now_m = time.monotonic()
            while self._write_timestamps and (now_m - self._write_timestamps[0] >= self.SHEETS_WRITE_WINDOW_SECONDS):
                self._write_timestamps.popleft()
            if len(self._write_timestamps) < self.SHEETS_WRITE_LIMIT_PER_WINDOW:
                self._write_timestamps.append(now_m)
                return
            wait_sec = max(1.0, self.SHEETS_WRITE_WINDOW_SECONDS - (now_m - self._write_timestamps[0]) + 0.5)
            self._emit_log(
                f"  🛡️ [智能配额保护] 已在 1 分钟内高速写入 {len(self._write_timestamps)} 次，"
                f"自动冷却 {int(round(wait_sec))} 秒以避开 Google 60次/分钟限流（待续: {action_desc}）..."
            )
            waited = 0.0
            while waited < wait_sec:
                if self._is_interrupted():
                    raise RuntimeError("任务已被中止。")
                rem = max(1, int(round(wait_sec - waited)))
                self._emit_progress(
                    -1,
                    f"🛡️ 防 Google 60次/分钟限流智能冷却中：剩余 {rem} 秒后自动继续（{action_desc}）...",
                )
                step = min(0.5, wait_sec - waited)
                time.sleep(step)
                waited += step

    def _call_with_retry(self, fn, action_desc="API 请求", max_retries=5, is_write=False):
        quota_delays = (6, 12, 20, 30, 45)
        net_delays = (2, 4, 8, 16, 32)
        for attempt in range(max_retries + 1):
            if self._is_interrupted():
                raise RuntimeError("任务已被中止。")
            if is_write:
                self._pace_write_quota(action_desc)
            try:
                return fn()
            except Exception as err:
                if attempt >= max_retries or not self._is_retryable_error(err):
                    raise
                is_q = self._is_quota_429_error(err)
                seq = quota_delays if is_q else net_delays
                delay = seq[min(attempt, len(seq) - 1)]
                tag = "Google 每分钟配额限流" if is_q else "网络波动"
                self._emit_log(
                    f"  ⏳ [{action_desc}] 触发{tag}，等待 {delay} 秒后自动重试 ({attempt+1}/{max_retries})..."
                )
                waited = 0.0
                while waited < delay:
                    if self._is_interrupted():
                        raise RuntimeError("任务已被中止。")
                    if is_q:
                        rem = max(1, int(round(delay - waited)))
                        self._emit_progress(-1, f"⏳ {tag}自动恢复中：等待 {rem} 秒后重试（{action_desc}）...")
                    time.sleep(0.5)
                    waited += 0.5

    # ── 读取工作表列表 ───────────────────────────────────────
    def fetch_sheets(self, gc, sheet_url):
        sheet_id = extract_spreadsheet_id(sheet_url)
        if not sheet_id:
            raise RuntimeError("请输入有效的母表链接或 ID！")
        self._emit_progress(35, "正在连接 Google 表格...")
        ss = self._call_with_retry(lambda: gc.open_by_key(sheet_id), "连接母表")
        self._emit_progress(65, "正在读取工作表列表...")
        worksheets = self._call_with_retry(lambda: ss.worksheets(), "读取工作表列表")
        sheet_list, prefix_map = [], {}
        for idx, ws in enumerate(worksheets):
            title = ws.title
            is_log = title == BACKUP_LOG_SHEET_NAME
            if re.match(r"^\d+$", title.strip()):
                cat = "纯数字"
            else:
                m = re.match(r"^([a-zA-Z\u4e00-\u9fa5]+|\d{2,4}[-_/年]?)", title)
                cat = m.group(1) if m else "其他"
            if not is_log:
                prefix_map[cat] = prefix_map.get(cat, 0) + 1
            sheet_list.append({
                "index": idx + 1,
                "id": ws.id,
                "title": title,
                "is_log": is_log,
                "category": cat,
            })
        patterns = [{"name": k, "count": v} for k, v in prefix_map.items() if v >= 2 or k == "纯数字"]
        patterns.sort(key=lambda x: x["count"], reverse=True)
        ckpt = load_checkpoint(sheet_id)
        res = {
            "title": ss.title,
            "sheet_id": sheet_id,
            "sheets": sheet_list,
            "patterns": patterns,
            "checkpoint": ckpt,
        }
        self._emit_progress(100, f"成功加载 {len(sheet_list)} 个工作表")
        return res

    # ── 单表选择性归档（支持断点续传 + 数据保真固化）─────────
    def execute_backup(self, gc, params):
        t0 = time.time()
        sheet_id = params.get("sheet_id") or extract_spreadsheet_id(params.get("sheet_url", ""))
        folder_id = extract_folder_id(params.get("folder_url", ""))
        selected_items = params.get("selected_items")
        selected_titles = params.get("selected_titles", [])
        del_master = params.get("delete_from_master", False)
        freeze_ref = params.get("freeze_master_summary", True)
        inherit_perms = params.get("inherit_permissions", True)
        backup_name = params.get("backup_name", "")
        resume_ckpt = params.get("resume_checkpoint")

        self._emit_progress(3, "正在打开母表...")
        master_ss = self._call_with_retry(lambda: gc.open_by_key(sheet_id), "打开母表")
        ws_list = self._call_with_retry(lambda: master_ss.worksheets(), "读取母表工作表")
        all_ws_by_id = {ws.id: ws for ws in ws_list}
        all_ws = {ws.title: ws for ws in ws_list}

        target_ws_list = []
        if selected_items:
            missing = []
            for item in selected_items:
                ws = all_ws_by_id.get(item["id"])
                if ws is None:
                    missing.append(item.get("title", str(item["id"])))
                else:
                    target_ws_list.append(ws)
            if missing:
                raise RuntimeError(
                    f"母表中找不到以下已勾选工作表（可能已被修改或删除），请重新读取：\n{', '.join(missing[:8])}"
                )
        else:
            target_ws_list = [all_ws[t] for t in selected_titles if t in all_ws]

        if not target_ws_list:
            raise RuntimeError("没有找到可备份的有效工作表！")

        titles_to_copy = [ws.title for ws in target_ws_list]
        target_ids = [ws.id for ws in target_ws_list]

        if del_master and (len(ws_list) - len(target_ws_list) <= 0):
            raise RuntimeError("Google 表格必须保留至少 1 个 Sheet，不能全部勾选删除！")

        now = datetime.datetime.now()
        if not backup_name:
            backup_name = f"{master_ss.title} - {now.strftime('%y%m%d')}"

        # 尝试从断点恢复已创建的备份文档与已复制工作表映射
        backup_ss = None
        default_ws_ids = []
        copied = {}  # title -> sheetId in backup
        if isinstance(resume_ckpt, dict) and resume_ckpt.get("backup_ss_id"):
            try:
                self._emit_progress(7, "🔄 正在连接上次断点备份文档，校验已完成进度...")
                backup_ss = self._call_with_retry(
                    lambda bid=resume_ckpt["backup_ss_id"]: gc.open_by_key(bid),
                    "连接断点备份文档",
                )
                existing_ws = self._call_with_retry(lambda: backup_ss.worksheets(), "读取断点文档工作表")
                existing_ids = {w.id for w in existing_ws}
                default_ws_ids = [sid for sid in resume_ckpt.get("default_ws_ids", []) if sid in existing_ids]
                prev_copied = resume_ckpt.get("copied", {}) or {}
                for t in titles_to_copy:
                    sid = prev_copied.get(t)
                    if sid in existing_ids:
                        copied[t] = sid
                backup_name = resume_ckpt.get("backup_name") or backup_ss.title
                self._emit_log(
                    f"🔄 已恢复断点文档【{backup_name}】：跳过已复制的 {len(copied)}/{len(titles_to_copy)} 个工作表，继续处理剩余部分"
                )
            except Exception as ck_err:
                self._emit_log(f"⚠️ 无法恢复旧断点文档（{ck_err}），将自动新建备份文档重新开始")
                backup_ss = None
                copied = {}
                default_ws_ids = []

        if backup_ss is None:
            self._emit_progress(8, f"正在创建备份文档: {backup_name}")
            backup_ss = self._call_with_retry(
                lambda: gc.create(backup_name, folder_id=folder_id) if folder_id else gc.create(backup_name),
                "创建备份文档",
                is_write=True,
            )
            default_ws_ids = [
                w.id for w in self._call_with_retry(lambda: backup_ss.worksheets(), "读取新备份表初始工作表")
            ]
            self._emit_log(f"✅ 已创建备份文档: {backup_name}")
            save_checkpoint(sheet_id, {
                "backup_ss_id": backup_ss.id,
                "backup_name": backup_name,
                "default_ws_ids": default_ws_ids,
                "selected_titles": titles_to_copy,
                "copied": copied,
            })

        total = len(target_ws_list)

        # ── ⚡ Step 1: 批量读取所有源 Sheet 原始值（UNFORMATTED_VALUE，保留数字/日期/布尔类型）──
        self._emit_progress(12, f"⚡ 批量读取 {total} 个工作表数据（保留数字/日期类型）...")
        src_values = self._batch_read(master_ss, titles_to_copy)
        src_hashes = {t: self._hash_sheet_values(src_values.get(t, [])) for t in titles_to_copy}

        # ── Step 2: 逐个 copy_to（跳过断点已复制项，每完成 1 张实时保存断点）──
        for idx, ws in enumerate(target_ws_list):
            pct = 18 + int((idx / total) * 38)
            elapsed = time.time() - t0
            if ws.title in copied:
                self._emit_progress(pct, f"[{fmt_time(elapsed)}] 断点跳过 [{idx+1}/{total}]: {ws.title}")
                self._emit_log(f"⏭️ 断点已存在，跳过复制 [{idx+1}/{total}]: {ws.title}")
                continue
            self._emit_progress(pct, f"[{fmt_time(elapsed)}] 复制结构 [{idx+1}/{total}]: {ws.title}")
            res = self._call_with_retry(
                lambda w=ws: w.copy_to(backup_ss.id),
                f"复制工作表 {ws.title}",
                is_write=True,
            )
            copied[ws.title] = res.get("sheetId")
            save_checkpoint(sheet_id, {
                "backup_ss_id": backup_ss.id,
                "backup_name": backup_name,
                "default_ws_ids": default_ws_ids,
                "selected_titles": titles_to_copy,
                "copied": copied,
            })
            self._emit_log(f"✓ 已复制 [{idx+1}/{total}]: {ws.title}")

        # ── ⚡ Step 3: 三合一原子请求（清理默认空白表 + 批量重命名 + 清空残留公式）──
        self._emit_progress(60, f"⚡ 合并执行清理空白表、重命名 {len(copied)} 个工作表并清除全部公式...")
        self._prepare_backup_sheets_atomic(backup_ss, default_ws_ids, copied)
        self._emit_log("✅ 空白表清理、重命名与公式清除已在单次批量请求中完成")

        # ── ⚡ Step 4: 大容量分批写入纯值（保留原数字/日期/复选框类型）──
        self._emit_progress(66, "⚡ 批量写入固化纯值（保留数字/日期/布尔类型）...")
        freeze_data = [{"range": f"{quote_sheet_title(t)}!A1", "values": v} for t, v in src_values.items() if v]
        self._batch_write(backup_ss, freeze_data)
        self._emit_log("✅ 全部工作表已彻底固化为纯值（0 残留函数且完整保留数值与日期类型）")

        # ── 🔍 Step 4.2: 回读全量内容 SHA-256 哈希校验 ──
        self._emit_progress(70, "🔍 正在回读并逐值哈希校验备份完整性...")
        self._verify_backup_integrity(backup_ss, titles_to_copy, src_hashes)
        self._emit_log(f"✅ 全量内容校验通过：{len(titles_to_copy)} 个工作表数据 100% 一致")

        # ── 🔑 Step 4.5: 继承原文档共享权限（可选）──
        perm_summary = ""
        if inherit_perms:
            self._emit_progress(73, "🔑 正在继承原文档共享权限（不发送邮件通知）...")
            p_ok, p_skip, p_fail = self._copy_permissions(gc, master_ss, backup_ss)
            perm_summary = (
                f"\n权限继承：同步 {p_ok} 项"
                + (f"（跳过 {p_skip} 项已有）" if p_skip else "")
                + (f"（失败 {p_fail} 项）" if p_fail else "")
            )
            self._emit_log(f"✅ 权限继承完成：新增 {p_ok} 项，跳过 {p_skip} 项，失败 {p_fail} 项")

        # ── ⚡ Step 5 & 6: 复核源表无并发修改 + 单次原子事务固化留存表并删除源表 ──
        if del_master:
            elapsed = time.time() - t0
            self._emit_progress(78, f"[{fmt_time(elapsed)}] 🔍 复核源表并原子执行固化与清理...")
            sel_id_set = set(target_ids)
            remaining_ws = (
                [w for w in ws_list if w.id not in sel_id_set and w.title != BACKUP_LOG_SHEET_NAME]
                if freeze_ref
                else []
            )
            self._freeze_and_delete_master_atomic(
                master_ss, target_ws_list, remaining_ws, titles_to_copy, src_hashes, freeze_ref
            )
            if freeze_ref and remaining_ws:
                self._emit_log("✅ 母表留存汇总表已与清理动作在同一次原子事务中固化（#REF! 风险消除）")
            self._emit_log(f"✅ 源表复核无变更，已彻底清理母表 {len(target_ws_list)} 个 Sheet")

        # ── Step 6.5: 追加 -ok 完成标记 ──
        self._emit_progress(92, "🏷️ 备份完成，正在为文档标题添加 -ok 完成标记...")
        final_ok_name = backup_name if backup_name.endswith("-ok") else f"{backup_name}-ok"
        try:
            self._call_with_retry(lambda: backup_ss.update_title(final_ok_name), "添加 -ok 完成标记", is_write=True)
            backup_name = final_ok_name
            self._emit_log(f"🏷️ 已标记完成名称: {backup_name}")
        except Exception as re_err:
            self._emit_log(f"⚠️ 追加 -ok 标记失败（备份数据已完整）: {re_err}")

        # ── Step 7: 双端安全写入【备份记录】──
        self._emit_progress(96, "正在向原母表与新备份文档写入【备份记录】...")
        log_status, log_detail = self._append_backup_log_safe(
            master_ss, backup_ss, backup_ss.url, backup_name, now, titles_to_copy,
            "已彻底清理释放体积" if del_master else "母表保留原数据",
        )
        if log_status == "both":
            log_summary = f"\n备份记录：已同步写入原母表（{log_detail}）与新备份文档末尾【备份记录】"
        elif log_status == "backup_fallback":
            log_summary = (
                f"\n\n⚠️ 备份记录提示：\n"
                f"新备份文档末尾已生成【备份记录】；原母表因{log_detail}未能写入。\n"
                f"（如需同时记录在原母表，请确认当前账号拥有原母表【编辑者】权限且未超工作表上限）"
            )
        elif log_status == "master":
            log_summary = f"\n备份记录：已写入原母表（{log_detail}）【备份记录】"
        else:
            log_summary = f"\n\n⚠️ 备份记录未能写入：{log_detail}\n（归档数据本身已 100% 校验完整）"

        # 全部步骤成功，清除断点文件
        clear_checkpoint(sheet_id)

        elapsed = time.time() - t0
        self._emit_progress(100, f"🎉 完成！总耗时 {fmt_time(elapsed)}")
        return (
            f"✅ 备份成功！\n文档：{backup_name}\n共归档 {len(titles_to_copy)} 个工作表"
            f"{perm_summary}\n总耗时：{fmt_time(elapsed)}{log_summary}"
        )

    # ── 批量多表全量备份（同样支持断点续传）──────────────────
    def execute_batch_multi(self, gc, params):
        t0 = time.time()
        urls = params.get("urls", [])
        folder_id = extract_folder_id(params.get("folder_url", ""))
        del_master = params.get("delete_from_master", False)
        freeze_ref = params.get("freeze_master_summary", True)
        inherit_perms = params.get("inherit_permissions", True)
        auto_resume = params.get("auto_resume", True)

        total_tables = len(urls)
        results = []

        for t_idx, url in enumerate(urls):
            sheet_id = extract_spreadsheet_id(url)
            if not sheet_id:
                self._emit_log(f"⚠️ [{t_idx+1}/{total_tables}] 无效的链接，跳过: {url}")
                results.append(("跳过", url, "无效链接"))
                continue

            try:
                pct_base = int((t_idx / total_tables) * 90)
                elapsed = time.time() - t0
                self._emit_progress(pct_base, f"[{fmt_time(elapsed)}] 处理第 {t_idx+1}/{total_tables} 个表格...")
                self._emit_log(f"\n═══ [{t_idx+1}/{total_tables}] 开始备份: {url[:60]}...")

                master_ss = self._call_with_retry(lambda sid=sheet_id: gc.open_by_key(sid), "打开母表")
                all_ws_list = self._call_with_retry(lambda ms=master_ss: ms.worksheets(), "读取母表工作表")

                target_ws_list = [ws for ws in all_ws_list if ws.title != BACKUP_LOG_SHEET_NAME]
                if not target_ws_list:
                    self._emit_log("  ⚠️ 没有可备份的工作表，跳过")
                    results.append(("跳过", master_ss.title, "无可备份 Sheet"))
                    continue

                if del_master and (len(all_ws_list) - len(target_ws_list) <= 0):
                    raise RuntimeError("母表不含【备份记录】等保留表，全量删除会违反 Google 至少保留 1 个 Sheet 的限制")

                titles_to_copy = [ws.title for ws in target_ws_list]
                target_ids = [ws.id for ws in target_ws_list]

                now = datetime.datetime.now()
                backup_name = f"{master_ss.title} - {now.strftime('%y%m%d')}"
                self._emit_log(f"  📄 母表: {master_ss.title} | {len(titles_to_copy)} 个工作表")

                backup_ss = None
                default_ws_ids = []
                copied = {}
                ckpt = load_checkpoint(sheet_id) if auto_resume else None
                if ckpt and ckpt.get("backup_ss_id"):
                    try:
                        backup_ss = self._call_with_retry(
                            lambda bid=ckpt["backup_ss_id"]: gc.open_by_key(bid),
                            "恢复批量断点文档",
                        )
                        existing_ids = {
                            w.id for w in self._call_with_retry(lambda bs=backup_ss: bs.worksheets(), "检查断点结构")
                        }
                        default_ws_ids = [sid for sid in ckpt.get("default_ws_ids", []) if sid in existing_ids]
                        for t in titles_to_copy:
                            sid = (ckpt.get("copied") or {}).get(t)
                            if sid in existing_ids:
                                copied[t] = sid
                        backup_name = ckpt.get("backup_name") or backup_ss.title
                        self._emit_log(f"  🔄 续传断点文档: {backup_name}（已跳过 {len(copied)} 个工作表）")
                    except Exception:
                        backup_ss = None
                        copied = {}
                        default_ws_ids = []

                if backup_ss is None:
                    backup_ss = self._call_with_retry(
                        lambda bn=backup_name: gc.create(bn, folder_id=folder_id) if folder_id else gc.create(bn),
                        "创建备份文档",
                        is_write=True,
                    )
                    default_ws_ids = [
                        w.id for w in self._call_with_retry(lambda bs=backup_ss: bs.worksheets(), "读取初始结构")
                    ]
                    self._emit_log(f"  ✅ 已创建: {backup_name}")
                    save_checkpoint(sheet_id, {
                        "backup_ss_id": backup_ss.id,
                        "backup_name": backup_name,
                        "default_ws_ids": default_ws_ids,
                        "selected_titles": titles_to_copy,
                        "copied": copied,
                    })

                self._emit_log("  ⚡ 批量读取数据（保留数字/日期类型）...")
                src_values = self._batch_read(master_ss, titles_to_copy)
                src_hashes = {t: self._hash_sheet_values(src_values.get(t, [])) for t in titles_to_copy}

                for idx, ws in enumerate(target_ws_list):
                    pct = pct_base + int((idx / len(target_ws_list)) * (90 // max(1, total_tables)))
                    if ws.title in copied:
                        self._emit_progress(pct, f"断点跳过 [{idx+1}/{len(target_ws_list)}]: {ws.title}")
                        continue
                    self._emit_progress(pct, f"复制 [{idx+1}/{len(target_ws_list)}]: {ws.title}")
                    res = self._call_with_retry(
                        lambda w=ws, bid=backup_ss.id: w.copy_to(bid),
                        f"复制工作表 {ws.title}",
                        is_write=True,
                    )
                    copied[ws.title] = res.get("sheetId")
                    save_checkpoint(sheet_id, {
                        "backup_ss_id": backup_ss.id,
                        "backup_name": backup_name,
                        "default_ws_ids": default_ws_ids,
                        "selected_titles": titles_to_copy,
                        "copied": copied,
                    })

                self._prepare_backup_sheets_atomic(backup_ss, default_ws_ids, copied)

                freeze_data = [{"range": f"{quote_sheet_title(t)}!A1", "values": v} for t, v in src_values.items() if v]
                self._batch_write(backup_ss, freeze_data)

                self._emit_log("  🔍 回读并逐值哈希校验备份完整性...")
                self._verify_backup_integrity(backup_ss, titles_to_copy, src_hashes)
                self._emit_log("  ✅ 全量内容校验通过")

                if inherit_perms:
                    self._emit_log("  🔑 正在同步原文档共享权限...")
                    p_ok, p_skip, p_fail = self._copy_permissions(gc, master_ss, backup_ss)
                    self._emit_log(
                        f"  ✅ 权限同步完成：新增 {p_ok} 项，跳过 {p_skip} 项"
                        + (f"，失败 {p_fail} 项" if p_fail else "")
                    )

                if del_master:
                    self._emit_log("  🔍 复核源表无并发修改并原子执行固化与清理...")
                    sel_id_set = set(target_ids)
                    remaining_ws = (
                        [w for w in all_ws_list if w.id not in sel_id_set and w.title != BACKUP_LOG_SHEET_NAME]
                        if freeze_ref
                        else []
                    )
                    self._freeze_and_delete_master_atomic(
                        master_ss, target_ws_list, remaining_ws, titles_to_copy, src_hashes, freeze_ref
                    )

                final_ok_name = backup_name if backup_name.endswith("-ok") else f"{backup_name}-ok"
                try:
                    self._call_with_retry(
                        lambda bs=backup_ss, fn=final_ok_name: bs.update_title(fn),
                        "添加 -ok 完成标记",
                        is_write=True,
                    )
                    backup_name = final_ok_name
                    self._emit_log(f"  🏷️ 已标记完成名称: {backup_name}")
                except Exception as re_err:
                    self._emit_log(f"  ⚠️ 追加 -ok 标记失败: {re_err}")

                log_status, log_detail = self._append_backup_log_safe(
                    master_ss, backup_ss, backup_ss.url, backup_name, now, titles_to_copy,
                    "全量备份已清理" if del_master else "全量备份保留",
                )
                if log_status == "backup_fallback":
                    res_note = f"{backup_name}（新备份表已写记录；母表因{log_detail}未写）"
                elif log_status == "failed":
                    res_note = f"{backup_name}（⚠️ 备份记录写入失败: {log_detail}）"
                else:
                    res_note = f"{backup_name}（母表与新备份表均已写入记录）"

                clear_checkpoint(sheet_id)
                results.append(("成功", master_ss.title, res_note))
                self._emit_log(f"  ✅ 完成！→ {res_note}")

            except Exception as e:
                self._emit_log(f"  ❌ 出错（已保留断点进度以便下次续传）: {e}")
                results.append(("失败", url[:40], str(e)[:120]))

        elapsed = time.time() - t0
        ok = sum(1 for r in results if r[0] == "成功")
        summary = f"批量备份完成！\n共处理 {len(urls)} 个表格：{ok} 个成功\n总耗时：{fmt_time(elapsed)}\n\n"
        for status, name, note in results:
            icon = "✅" if status == "成功" else ("⚠️" if status == "跳过" else "❌")
            summary += f"{icon} {name}\n   → {note}\n"

        self._emit_progress(100, f"🎉 批量备份完成！耗时 {fmt_time(elapsed)}")
        return summary, ok == len(urls)

    # ── 底层批量读写与固化辅助 ───────────────────────────────
    def _batch_read(self, ss, titles, chunk_size=20):
        result = {}
        if not titles:
            return result
        for i in range(0, len(titles), chunk_size):
            chunk = titles[i:i + chunk_size]
            ranges = [quote_sheet_title(t) for t in chunk]
            try:
                resp = self._call_with_retry(
                    lambda r=ranges: ss.values_batch_get(
                        r,
                        params={
                            "valueRenderOption": "UNFORMATTED_VALUE",
                            "dateTimeRenderOption": "SERIAL_NUMBER",
                        },
                    ),
                    "批量读取数据",
                )
                value_ranges = resp.get("valueRanges", []) if isinstance(resp, dict) else resp
                if not isinstance(value_ranges, list) or len(value_ranges) != len(chunk):
                    raise RuntimeError(
                        f"批量读取返回数量不匹配（期望 {len(chunk)}，实际 {len(value_ranges) if isinstance(value_ranges, list) else '非列表'}）"
                    )
                for orig_title, item in zip(chunk, value_ranges):
                    if not isinstance(item, dict):
                        raise RuntimeError(f"批量读取工作表 [{orig_title}] 返回格式异常")
                    result[orig_title] = item.get("values", [])
            except Exception as e:
                self._emit_log(f"  ⚠️ 批量读取失败，改逐个读取 ({len(chunk)} 个): {e}")
                for idx, title in enumerate(chunk, 1):
                    self._emit_log(f"  ⏳ 逐个读取 [{idx}/{len(chunk)}]: {title}")
                    try:
                        ws = self._call_with_retry(lambda t=title: ss.worksheet(t), f"定位工作表 {title}")
                        result[title] = self._call_with_retry(
                            lambda w=ws: w.get_all_values(
                                value_render_option="UNFORMATTED_VALUE",
                                date_time_render_option="SERIAL_NUMBER",
                            ),
                            f"读取工作表 {title}",
                        )
                    except Exception as e2:
                        raise RuntimeError(f"读取工作表 [{title}] 失败，已中止以防数据丢失: {e2}") from e2
        return result

    def _prepare_backup_sheets_atomic(self, backup_ss, default_ws_ids, copied):
        id_to_title = {v: k for k, v in copied.items()}
        sheet_ids = list(copied.values())
        reqs = []
        if default_ws_ids and copied:
            for sid in default_ws_ids:
                reqs.append({"deleteSheet": {"sheetId": sid}})
        for sid, title in id_to_title.items():
            reqs.append({
                "updateSheetProperties": {
                    "properties": {"sheetId": sid, "title": title},
                    "fields": "title",
                }
            })
        for sid in sheet_ids:
            reqs.append({
                "updateCells": {
                    "range": {"sheetId": sid},
                    "fields": "userEnteredValue",
                }
            })
        try:
            self._call_with_retry(
                lambda: backup_ss.batch_update({"requests": reqs}),
                "合并清理空白表、重命名与去公式",
                is_write=True,
            )
            return
        except Exception as e:
            self._emit_log(f"  ⚠️ 三合一批量准备失败，自动降级为分步执行: {e}")
            if default_ws_ids and copied:
                try:
                    self._call_with_retry(
                        lambda: backup_ss.batch_update({
                            "requests": [{"deleteSheet": {"sheetId": sid}} for sid in default_ws_ids]
                        }),
                        "清理初始空白工作表",
                        is_write=True,
                    )
                    default_ws_ids = []
                except Exception:
                    pass
            self._batch_rename(backup_ss, id_to_title)
            self._batch_clear_values(backup_ss, sheet_ids)
            if default_ws_ids:
                try:
                    self._call_with_retry(
                        lambda: backup_ss.batch_update({
                            "requests": [{"deleteSheet": {"sheetId": sid}} for sid in default_ws_ids]
                        }),
                        "兜底清理初始空白工作表",
                        is_write=True,
                    )
                except Exception:
                    pass

    def _batch_write(self, ss, data, chunk_size=40, max_cells_per_chunk=250000):
        if not data:
            return
        chunks = []
        cur_chunk = []
        cur_cells = 0
        for item in data:
            rows = item.get("values") or []
            item_cells = sum(len(r) for r in rows)
            if cur_chunk and (len(cur_chunk) >= chunk_size or (cur_cells + item_cells > max_cells_per_chunk)):
                chunks.append(cur_chunk)
                cur_chunk = []
                cur_cells = 0
            cur_chunk.append(item)
            cur_cells += item_cells
        if cur_chunk:
            chunks.append(cur_chunk)

        for chunk in chunks:
            try:
                self._call_with_retry(
                    lambda c=chunk: ss.values_batch_update({
                        "valueInputOption": "RAW",
                        "data": c,
                    }),
                    f"批量写入纯值({len(chunk)}个表)",
                    is_write=True,
                )
            except Exception as e:
                self._emit_log(f"  ⚠️ 批量写入失败，改逐个写入 ({len(chunk)} 个): {e}")
                for idx, item in enumerate(chunk, 1):
                    range_name = item["range"].split("!")[0]
                    if range_name.startswith("'") and range_name.endswith("'"):
                        sheet_name = range_name[1:-1].replace("''", "'")
                    else:
                        sheet_name = range_name
                    self._emit_log(f"  ⏳ 逐个写入 [{idx}/{len(chunk)}]: {sheet_name}")
                    try:
                        ws = self._call_with_retry(lambda s=sheet_name: ss.worksheet(s), f"定位工作表 {sheet_name}")
                        self._call_with_retry(
                            lambda w=ws, v=item["values"]: w.update(values=v, range_name="A1", value_input_option="RAW"),
                            f"写入工作表 {sheet_name}",
                            is_write=True,
                        )
                    except Exception as e2:
                        raise RuntimeError(f"写入工作表 [{sheet_name}] 失败，已中止且未删除母表数据: {e2}") from e2

    def _batch_clear_values(self, ss, sheet_ids):
        if not sheet_ids:
            return
        requests = [
            {"updateCells": {"range": {"sheetId": sid}, "fields": "userEnteredValue"}}
            for sid in sheet_ids
        ]
        try:
            self._call_with_retry(lambda: ss.batch_update({"requests": requests}), "批量清空残留公式", is_write=True)
        except Exception as e:
            self._emit_log(f"  ⚠️ 批量清空旧公式失败，改逐表清空: {e}")
            for sid in sheet_ids:
                try:
                    self._call_with_retry(
                        lambda s=sid: ss.batch_update({
                            "requests": [{"updateCells": {"range": {"sheetId": s}, "fields": "userEnteredValue"}}]
                        }),
                        f"清空工作表公式({sid})",
                        is_write=True,
                    )
                except Exception as e2:
                    raise RuntimeError(f"清空工作表(id={sid})公式失败，已中止以防残留函数: {e2}") from e2

    def _batch_freeze_in_place(self, ss, sheet_ids):
        if not sheet_ids:
            return
        requests = [
            {
                "copyPaste": {
                    "source": {"sheetId": sid},
                    "destination": {"sheetId": sid},
                    "pasteType": "PASTE_VALUES",
                }
            }
            for sid in sheet_ids
        ]
        self._call_with_retry(lambda: ss.batch_update({"requests": requests}), "汇总表原地固化", is_write=True)

    def _batch_rename(self, ss, id_to_title):
        if not id_to_title:
            return
        requests = [
            {"updateSheetProperties": {"properties": {"sheetId": sid, "title": title}, "fields": "title"}}
            for sid, title in id_to_title.items()
        ]
        try:
            self._call_with_retry(lambda: ss.batch_update({"requests": requests}), "批量重命名工作表", is_write=True)
        except Exception as e:
            raise RuntimeError(f"批量重命名备份工作表失败，已中止且未删除母表数据: {e}") from e

    def _freeze_remaining_atomic(self, master_ss, remaining_ws):
        rem_ids = [w.id for w in remaining_ws]
        try:
            self._batch_freeze_in_place(master_ss, rem_ids)
            return
        except Exception as fe:
            self._emit_log(f"  ⚠️ 批量原地固化失败，改逐表原子原地固化: {fe}")
            failed = []
            for w in remaining_ws:
                try:
                    self._batch_freeze_in_place(master_ss, [w.id])
                except Exception as fe2:
                    failed.append(f"{w.title}({fe2})")
            if failed:
                raise RuntimeError(
                    "母表留存汇总表原地固化失败，为防止清空或损坏汇总表数据已中止（未删除母表、未标 -ok）：\n"
                    + "\n".join(failed[:6])
                )

    @staticmethod
    def _norm_cell_for_hash(c):
        if c is None or c == "":
            return ""
        if isinstance(c, bool):
            return c
        if isinstance(c, float):
            return int(c) if c.is_integer() else round(c, 12)
        if isinstance(c, int):
            return c
        return str(c).replace("\r\n", "\n").replace("\r", "\n")

    @classmethod
    def _hash_sheet_values(cls, rows):
        norm = []
        for row in (rows or []):
            r = [cls._norm_cell_for_hash(c) for c in row]
            while r and r[-1] == "":
                r.pop()
            norm.append(r)
        while norm and not norm[-1]:
            norm.pop()
        payload = json.dumps(norm, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def _verify_backup_integrity(self, backup_ss, expected_titles, src_hashes):
        dst_ws = self._call_with_retry(lambda: backup_ss.worksheets(), "回读备份表结构")
        dst_titles = {w.title for w in dst_ws}
        missing = [t for t in expected_titles if t not in dst_titles]
        if missing:
            raise RuntimeError(
                f"完整性校验失败：备份文档缺少工作表 {', '.join(missing[:8])}，已中止且未删除母表数据！"
            )
        dst_values = self._batch_read(backup_ss, expected_titles)
        mismatches = []
        for title in expected_titles:
            dst_hash = self._hash_sheet_values(dst_values.get(title, []))
            if dst_hash != src_hashes.get(title):
                mismatches.append(title)
        if mismatches:
            raise RuntimeError(
                f"全量内容校验失败（以下工作表备份内容与源表不完全一致），已中止且未删除母表数据：\n{', '.join(mismatches[:8])}"
            )

    def _verify_source_unchanged(self, master_ss, expected_titles, src_hashes):
        latest_values = self._batch_read(master_ss, expected_titles)
        changed = []
        for title in expected_titles:
            latest_hash = self._hash_sheet_values(latest_values.get(title, []))
            if latest_hash != src_hashes.get(title):
                changed.append(title)
        if changed:
            raise RuntimeError(
                f"检测到备份期间母表以下工作表被修改，为防止丢失新增数据已中止删除（原数据完好，备份未标 -ok）：\n"
                f"{', '.join(changed[:8])}\n\n请确认无人编辑后重新备份。"
            )

    def _freeze_and_delete_master_atomic(self, master_ss, target_ws_list, remaining_ws, titles_to_copy, src_hashes, freeze_ref):
        self._verify_source_unchanged(master_ss, titles_to_copy, src_hashes)
        reqs = []
        if freeze_ref and remaining_ws:
            for w in remaining_ws:
                reqs.append({
                    "copyPaste": {
                        "source": {"sheetId": w.id},
                        "destination": {"sheetId": w.id},
                        "pasteType": "PASTE_VALUES",
                    }
                })
        for ws in target_ws_list:
            reqs.append({"deleteSheet": {"sheetId": ws.id}})
        try:
            self._call_with_retry(lambda: master_ss.batch_update({"requests": reqs}), "原子固化并清理母表", is_write=True)
            return
        except Exception as e:
            self._emit_log(f"  ⚠️ 合并原子固化与清理失败，改为分步并在删除前二次复核: {e}")
            if freeze_ref and remaining_ws:
                self._freeze_remaining_atomic(master_ss, remaining_ws)
            self._verify_source_unchanged(master_ss, titles_to_copy, src_hashes)
            self._delete_sheets_strict(master_ss, target_ws_list)

    def _delete_sheets_strict(self, master_ss, target_ws_list):
        if not target_ws_list:
            return
        reqs = [{"deleteSheet": {"sheetId": ws.id}} for ws in target_ws_list]
        try:
            self._call_with_retry(lambda: master_ss.batch_update({"requests": reqs}), "批量清理母表工作表", is_write=True)
            return
        except Exception as de:
            self._emit_log(f"  ⚠️ 批量删除失败，改为逐个删除: {de}")
            failed = []
            for ws in target_ws_list:
                try:
                    self._call_with_retry(lambda w=ws: master_ss.del_worksheet(w), f"删除工作表 {ws.title}", is_write=True)
                except Exception as e2:
                    failed.append(f"{ws.title}({e2})")
            if failed:
                raise RuntimeError(
                    f"备份文档已创建并校验完整，但母表有 {len(failed)} 个工作表清理失败（未追加 -ok 标记）：\n"
                    + "\n".join(failed[:6])
                )

    @staticmethod
    def _build_link_cell(text, url):
        clean_text = str(text or "表格文档").replace("\n", " ").replace("\r", " ").strip()
        clean_url = str(url or "").strip().replace("\n", "").replace("\r", "")
        if clean_url.startswith("https://"):
            return {
                "userEnteredValue": {"stringValue": clean_text},
                "userEnteredFormat": {
                    "textFormat": {
                        "link": {"uri": clean_url},
                        "foregroundColor": {"red": 0.07, "green": 0.33, "blue": 0.8},
                        "underline": True,
                    }
                },
            }
        return {"userEnteredValue": {"stringValue": clean_text}}

    def _write_backup_log_to_sheet(self, target_ss, backup_url, backup_name, now, titles_to_copy, note, master_url="", master_title=""):
        ws_list = self._call_with_retry(lambda: target_ss.worksheets(), "查询备份记录表")
        log_ws = None
        tab_pos = len(ws_list) + 1
        for idx, w in enumerate(ws_list, 1):
            if w.title == BACKUP_LOG_SHEET_NAME:
                log_ws = w
                tab_pos = idx
                break

        include_master_col = bool(master_url or master_title)
        rows_to_append = []
        reqs = []

        if log_ws is None:
            cols_cnt = 7 if include_master_col else 6
            log_ws = self._call_with_retry(
                lambda: target_ss.add_worksheet(title=BACKUP_LOG_SHEET_NAME, rows=200, cols=cols_cnt),
                "创建备份记录表",
                is_write=True,
            )
            headers = ["备份时间", "备份文档名称 (点击直达)"]
            if include_master_col:
                headers.append("原母表名称 (点击直达)")
            headers.extend(["归档Sheet数", "归档Sheet列表", "状态说明"])
            header_cells = [
                {"userEnteredValue": {"stringValue": h}, "userEnteredFormat": {"textFormat": {"bold": True}}}
                for h in headers
            ]
            rows_to_append.append({"values": header_cells})
        else:
            if getattr(log_ws, "_properties", {}).get("hidden", False):
                reqs.append({
                    "updateSheetProperties": {
                        "properties": {"sheetId": log_ws.id, "hidden": False},
                        "fields": "hidden",
                    }
                })

        date_full = now.strftime("%Y-%m-%d %H:%M:%S")
        s_list = ", ".join(titles_to_copy[:8]) + (f" 等共{len(titles_to_copy)}个" if len(titles_to_copy) > 8 else "")

        row_values = [
            {"userEnteredValue": {"stringValue": date_full}},
            self._build_link_cell(backup_name or "备份文档", backup_url),
        ]
        if include_master_col:
            row_values.append(self._build_link_cell(master_title or "原母表", master_url))
        row_values.extend([
            {"userEnteredValue": {"numberValue": len(titles_to_copy)}},
            {"userEnteredValue": {"stringValue": s_list}},
            {"userEnteredValue": {"stringValue": str(note)}},
        ])
        rows_to_append.append({"values": row_values})

        reqs.append({
            "appendCells": {
                "sheetId": log_ws.id,
                "rows": rows_to_append,
                "fields": "userEnteredValue,userEnteredFormat.textFormat",
            }
        })

        self._call_with_retry(
            lambda: target_ss.batch_update({"requests": reqs}),
            "写入备份记录",
            is_write=True,
        )
        return tab_pos

    @staticmethod
    def _summarize_log_error(err):
        msg = str(err)
        low = msg.lower()
        if "403" in low or "caller does not have permission" in low or "insufficient permissions" in low:
            return "对原母表无编辑权限（只读）"
        if "protected" in low:
            return "原母表【备份记录】受保护无法写入"
        if "10000000" in low or "above the limit" in low:
            return "原母表已达 Google 1000万单元格上限"
        return msg[:80]

    def _append_backup_log_safe(self, master_ss, backup_ss, backup_url, backup_name, now, titles_to_copy, note):
        master_url = getattr(master_ss, "url", "")
        master_title = getattr(master_ss, "title", "原母表")

        backup_ok, backup_err = False, ""
        try:
            b_pos = self._write_backup_log_to_sheet(
                backup_ss, backup_url, backup_name, now, titles_to_copy, note,
                master_url=master_url, master_title=master_title,
            )
            backup_ok = True
            self._emit_log(f"✅ 已在新备份文档末尾（第 {b_pos} 个标签页）生成【备份记录】")
        except Exception as be:
            backup_err = self._summarize_log_error(be)
            self._emit_log(f"⚠️ 新备份文档写入【备份记录】失败: {backup_err}")

        try:
            m_pos = self._write_backup_log_to_sheet(
                master_ss, backup_url, backup_name, now, titles_to_copy, note
            )
            pos_desc = f"第 {m_pos} 个标签页"
            self._emit_log(f"✅ 已将备份记录同步写入原母表（{pos_desc}）【备份记录】")
            return ("both" if backup_ok else "master"), pos_desc
        except Exception as me:
            m_reason = self._summarize_log_error(me)
            if backup_ok:
                self._emit_log(f"⚠️ 原母表未能写入【备份记录】（{m_reason}），记录已保存在新备份文档末尾")
                return "backup_fallback", m_reason
            return "failed", f"原母表({m_reason}) / 备份表({backup_err})"

    def _copy_permissions(self, gc, master_ss, backup_ss):
        role_rank = {
            "owner": 5, "organizer": 4, "fileOrganizer": 3,
            "writer": 2, "commenter": 1, "reader": 0,
        }
        try:
            src_perms = self._call_with_retry(lambda: master_ss.list_permissions(), "读取原文档共享权限")
        except Exception as e:
            self._emit_log(f"  ⚠️ 无法读取原文档权限列表（可能无权查看共享设置）: {e}")
            return 0, 0, 1

        existing = {}
        try:
            dst_perms = self._call_with_retry(lambda: backup_ss.list_permissions(), "读取备份文档已有权限")
            for p in dst_perms:
                if p.get("deleted"):
                    continue
                ptype = p.get("type", "")
                target = (p.get("emailAddress") or p.get("domain") or "").lower()
                rank = role_rank.get(p.get("role", ""), -1)
                key = (ptype, target)
                if rank > existing.get(key, -1):
                    existing[key] = rank
        except Exception:
            pass

        ok_cnt, skip_cnt, fail_cnt = 0, 0, 0
        for p in src_perms:
            if p.get("deleted"):
                continue
            ptype = p.get("type", "")
            orig_role = p.get("role", "")
            if ptype not in ("user", "group", "domain", "anyone"):
                continue
            if orig_role in ("owner", "organizer", "fileOrganizer"):
                target_role = "writer"
            elif orig_role in ("writer", "commenter", "reader"):
                target_role = orig_role
            else:
                continue

            if ptype in ("user", "group"):
                value = p.get("emailAddress")
                if not value:
                    continue
                key = (ptype, value.lower())
            elif ptype == "domain":
                value = p.get("domain")
                if not value:
                    continue
                key = (ptype, value.lower())
            else:
                value = None
                key = ("anyone", "")

            if existing.get(key, -1) >= role_rank.get(target_role, 0):
                skip_cnt += 1
                continue

            with_link = not p.get("allowFileDiscovery", False)
            try:
                self._call_with_retry(
                    lambda v=value, pt=ptype, tr=target_role, wl=with_link: gc.insert_permission(
                        backup_ss.id, v, perm_type=pt, role=tr, notify=False, with_link=wl,
                    ),
                    f"同步权限 {value or '任何人'}",
                )
                existing[key] = role_rank.get(target_role, 0)
                ok_cnt += 1
                label = value if value else "任何人(链接)"
                self._emit_log(f"  🔑 已同步权限: {label} ({target_role})")
            except Exception as pe:
                fail_cnt += 1
                label = value if value else "任何人(链接)"
                self._emit_log(f"  ⚠️ 权限同步失败 [{label}]: {pe}")

        return ok_cnt, skip_cnt, fail_cnt


def run_scheduled_headless():
    """无人值守命令行入口（--run-scheduled）：无需图形界面，按配置自动跑完定时任务并写入本地日志"""
    cfg_path = get_config_file(create_dir=False)
    if not os.path.exists(cfg_path):
        append_log_file("[定时任务] 未找到本地配置文件，退出。")
        return 1
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception as e:
        append_log_file(f"[定时任务] 读取配置失败: {e}")
        return 1

    sched = cfg.get("schedule", {})
    cred_file = cfg.get("cred_file", "").strip()
    urls = [u.strip() for u in sched.get("urls", []) if extract_spreadsheet_id(u)]
    if not cred_file or not os.path.exists(cred_file):
        append_log_file("[定时任务] 授权凭据文件不存在，中止执行。")
        return 1
    if not urls:
        append_log_file("[定时任务] 未配置有效的定时备份表格链接，跳过。")
        return 0

    append_log_file(f"=== [定时自动备份] 开始后台静默执行，共 {len(urls)} 个表格 ===")

    def _log(msg):
        append_log_file(f"[定时] {msg}")

    engine = SheetsEngine(on_log=_log)
    try:
        gc = engine.build_client(cred_file, allow_interactive_oauth=False)
        summary, all_ok = engine.execute_batch_multi(gc, {
            "urls": urls,
            "folder_url": sched.get("folder_url", ""),
            "delete_from_master": False,  # 后台定时模式强制禁止自动删母表，确保数据绝对安全
            "freeze_master_summary": True,
            "inherit_permissions": sched.get("inherit_permissions", True),
            "auto_resume": True,
        })
        append_log_file(f"=== [定时自动备份完成] ===\n{summary}")
        sched["last_run_slot"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        sched["last_run_status"] = "成功" if all_ok else "部分失败"
        cfg["schedule"] = sched
        get_app_data_dir(create=True)
        with open(cfg_path, "w", encoding="utf-8") as wf:
            json.dump(cfg, wf, ensure_ascii=False, indent=2)
        return 0 if all_ok else 1
    except Exception as e:
        append_log_file(f"[定时自动备份异常] {e}")
        return 1
