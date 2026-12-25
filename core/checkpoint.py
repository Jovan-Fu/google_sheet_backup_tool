# -*- coding: utf-8 -*-
"""断点续传状态管理器：安全保存/恢复中断的备份任务，严禁路径穿越，绝不存储任何凭据"""

import datetime
import hashlib
import json
import os
import sys

from core.paths import get_checkpoint_dir


def _checkpoint_file_path(master_sheet_id, create_dir=False):
    # 对 master_sheet_id 做 SHA-256 哈希命名，100% 杜绝任何路径穿越风险
    key = hashlib.sha256(str(master_sheet_id).strip().encode("utf-8")).hexdigest()[:24]
    cdir = get_checkpoint_dir(create=create_dir)
    return os.path.join(cdir, f"ckpt_{key}.json")


def save_checkpoint(master_sheet_id, data):
    """原子写入断点文件（先写临时文件再替换，防止断电写坏）"""
    path = _checkpoint_file_path(master_sheet_id, create_dir=True)
    payload = dict(data)
    payload["master_sheet_id"] = str(master_sheet_id)
    payload["updated_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)
    if sys.platform != "win32":
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
    return path


def load_checkpoint(master_sheet_id):
    """读取指定母表未完成的断点记录；不存在或损坏时返回 None"""
    path = _checkpoint_file_path(master_sheet_id, create_dir=False)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not data.get("backup_ss_id"):
            return None
        return data
    except Exception:
        return None


def clear_checkpoint(master_sheet_id):
    """备份全部完成后清理对应断点文件"""
    path = _checkpoint_file_path(master_sheet_id, create_dir=False)
    if os.path.exists(path):
        try:
            os.remove(path)
            return True
        except Exception:
            return False
    return False
