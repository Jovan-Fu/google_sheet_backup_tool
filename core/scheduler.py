# -*- coding: utf-8 -*-
"""定时自动备份调度计算与跨平台系统定时任务模板生成（Windows schtasks / macOS launchd）"""

import datetime
import html
import os
import sys

WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
_SCHTASKS_DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]


def compute_next_run(schedule_cfg, now=None):
    """计算下一次定时备份的本地触发时间"""
    now = now or datetime.datetime.now()
    mode = schedule_cfg.get("frequency", "weekly")  # "daily" | "weekly"
    hour = int(schedule_cfg.get("hour", 3))
    minute = int(schedule_cfg.get("minute", 0))
    weekday = int(schedule_cfg.get("weekday", 6))  # 0=周一 .. 6=周日

    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if mode == "daily":
        if candidate <= now:
            candidate += datetime.timedelta(days=1)
        return candidate

    # weekly
    days_ahead = (weekday - now.weekday()) % 7
    candidate += datetime.timedelta(days=days_ahead)
    if candidate <= now:
        candidate += datetime.timedelta(days=7)
    return candidate


def is_schedule_due(schedule_cfg, now=None):
    """判断当前分钟是否命中定时计划且本分钟尚未执行过"""
    if not schedule_cfg or not schedule_cfg.get("enabled", False):
        return False
    now = now or datetime.datetime.now()
    slot = now.strftime("%Y-%m-%d %H:%M")
    if schedule_cfg.get("last_run_slot") == slot:
        return False
    hour = int(schedule_cfg.get("hour", 3))
    minute = int(schedule_cfg.get("minute", 0))
    if now.hour != hour or now.minute != minute:
        return False
    mode = schedule_cfg.get("frequency", "weekly")
    if mode == "weekly":
        weekday = int(schedule_cfg.get("weekday", 6))
        if now.weekday() != weekday:
            return False
    return True


def _resolve_cli_command():
    """生成用于系统计划任务的命令路径（自动区分打包 EXE 与源码模式）"""
    if getattr(sys, "frozen", False):
        return os.path.abspath(sys.executable), ["--run-scheduled"]
    main_py = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backup_tool_gui.py")
    return os.path.abspath(sys.executable), [main_py, "--run-scheduled"]


def generate_windows_schtasks_command(schedule_cfg):
    """生成安全的 Windows 任务计划注册命令（供用户审阅后在终端粘贴执行，不静默修改系统）"""
    exe_path, args = _resolve_cli_command()
    # 严格双引号包裹路径，防空格拆分
    if len(args) == 1:
        tr = f'\\"{exe_path}\\" {args[0]}'
    else:
        tr = f'\\"{exe_path}\\" \\"{args[0]}\\" {args[1]}'

    hour = max(0, min(23, int(schedule_cfg.get("hour", 3))))
    minute = max(0, min(59, int(schedule_cfg.get("minute", 0))))
    st = f"{hour:02d}:{minute:02d}"
    mode = schedule_cfg.get("frequency", "weekly")
    if mode == "daily":
        return f'schtasks /Create /TN "GoogleSheetAutoBackup" /TR "{tr}" /SC DAILY /ST {st} /F'
    wd = max(0, min(6, int(schedule_cfg.get("weekday", 6))))
    return f'schtasks /Create /TN "GoogleSheetAutoBackup" /TR "{tr}" /SC WEEKLY /D {_SCHTASKS_DAYS[wd]} /ST {st} /F'


def generate_macos_launchd_plist(schedule_cfg):
    """生成标准的 macOS launchd 用户级 plist（保存到 ~/Library/LaunchAgents/com.googlesheet.backuptool.plist）"""
    exe_path, args = _resolve_cli_command()
    hour = max(0, min(23, int(schedule_cfg.get("hour", 3))))
    minute = max(0, min(59, int(schedule_cfg.get("minute", 0))))
    mode = schedule_cfg.get("frequency", "weekly")
    # launchd Weekday: 0=Sunday, 1=Monday .. 6=Saturday
    wd_py = max(0, min(6, int(schedule_cfg.get("weekday", 6))))
    wd_launchd = (wd_py + 1) % 7

    prog_args = "\n".join(f"        <string>{html.escape(a)}</string>" for a in [exe_path] + args)
    cal_lines = [
        f"        <key>Hour</key><integer>{hour}</integer>",
        f"        <key>Minute</key><integer>{minute}</integer>",
    ]
    if mode == "weekly":
        cal_lines.insert(0, f"        <key>Weekday</key><integer>{wd_launchd}</integer>")
    cal_block = "\n".join(cal_lines)

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0">\n'
        '<dict>\n'
        '    <key>Label</key>\n'
        '    <string>com.googlesheet.backuptool</string>\n'
        '    <key>ProgramArguments</key>\n'
        '    <array>\n'
        f'{prog_args}\n'
        '    </array>\n'
        '    <key>StartCalendarInterval</key>\n'
        '    <dict>\n'
        f'{cal_block}\n'
        '    </dict>\n'
        '    <key>RunAtLoad</key>\n'
        '    <false/>\n'
        '</dict>\n'
        '</plist>\n'
    )
