# -*- coding: utf-8 -*-
"""安全令牌存储（Windows DPAPI / macOS Keychain + Fernet）与本地日志文件落盘"""

import base64
import ctypes
import datetime
import hashlib
import json
import os
import platform
import sys

if sys.platform == "win32":
    import ctypes.wintypes

from google.oauth2.credentials import Credentials

from core.paths import BASE_DIR, SCOPES, get_app_data_dir, get_log_dir

if sys.platform == "win32":
    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptProtectData.restype = ctypes.wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.restype = ctypes.wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p

_POSIX_ENC_PREFIX = b"FERNET1:"
_KEYRING_SERVICE = "google_sheet_backup_tool"
_KEYRING_ACCOUNT = "token_master_key"


def _get_posix_fernet():
    """在 macOS / Linux 下优先使用系统钥匙串（macOS Keychain / keyring）保存加密主密钥，不可用时回退至 0600 本地盐派生"""
    try:
        from cryptography.fernet import Fernet
    except Exception:
        return None

    try:
        import keyring
        kc_key = keyring.get_password(_KEYRING_SERVICE, _KEYRING_ACCOUNT)
        if not kc_key:
            kc_key = Fernet.generate_key().decode("ascii")
            keyring.set_password(_KEYRING_SERVICE, _KEYRING_ACCOUNT, kc_key)
        return Fernet(kc_key.encode("ascii"))
    except Exception:
        pass

    try:
        adir = get_app_data_dir(create=True)
        salt_file = os.path.join(adir, ".token_key_salt")
        if os.path.exists(salt_file):
            with open(salt_file, "rb") as f:
                salt = f.read()
        else:
            salt = os.urandom(32)
            with open(salt_file, "wb") as f:
                f.write(salt)
            try:
                os.chmod(salt_file, 0o600)
            except Exception:
                pass
        uid_str = str(getattr(os, "getuid", lambda: 0)())
        ident = f"gsheet-backup-v2|{platform.system()}|{uid_str}".encode("utf-8")
        dk = hashlib.pbkdf2_hmac("sha256", ident, salt, 200_000, dklen=32)
        return Fernet(base64.urlsafe_b64encode(dk))
    except Exception:
        return None


def dpapi_protect(data_bytes):
    if sys.platform != "win32":
        fernet = _get_posix_fernet()
        if fernet is not None:
            return _POSIX_ENC_PREFIX + fernet.encrypt(data_bytes)
        return data_bytes
    buf = ctypes.create_string_buffer(data_bytes, len(data_bytes))
    blob_in = _DATA_BLOB(len(data_bytes), buf)
    blob_out = _DATA_BLOB()
    if not _crypt32.CryptProtectData(
        ctypes.byref(blob_in), None, None, None, None, 0x1, ctypes.byref(blob_out)
    ):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        _kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def dpapi_unprotect(enc_bytes):
    if sys.platform != "win32":
        if enc_bytes.startswith(_POSIX_ENC_PREFIX):
            fernet = _get_posix_fernet()
            if fernet is None:
                raise RuntimeError("缺少 cryptography 库，无法解密本地令牌")
            return fernet.decrypt(enc_bytes[len(_POSIX_ENC_PREFIX):])
        return enc_bytes
    buf = ctypes.create_string_buffer(enc_bytes, len(enc_bytes))
    blob_in = _DATA_BLOB(len(enc_bytes), buf)
    blob_out = _DATA_BLOB()
    if not _crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0x1, ctypes.byref(blob_out)
    ):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        _kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def _get_token_dir(create=False):
    tdir = os.path.join(get_app_data_dir(create=create), "tokens")
    if create:
        os.makedirs(tdir, exist_ok=True)
        if sys.platform != "win32":
            try:
                os.chmod(tdir, 0o700)
            except Exception:
                pass
    return tdir


def _token_paths(cred_path, create_dir=False):
    abs_bytes = os.path.abspath(cred_path).encode("utf-8")
    sha_h = hashlib.sha256(abs_bytes).hexdigest()[:16]
    tdir = _get_token_dir(create=create_dir)
    secure_path = os.path.join(tdir, f"token_{sha_h}.dpapi")
    norm_md5 = hashlib.md5(abs_bytes, usedforsecurity=False).hexdigest()[:8]
    raw_md5 = hashlib.md5(cred_path.encode("utf-8"), usedforsecurity=False).hexdigest()[:8]
    legacy_dpapi_paths = [os.path.join(tdir, f"token_{norm_md5}.dpapi")]
    legacy_json_paths = list({
        os.path.join(BASE_DIR, f"token_{norm_md5}.json"),
        os.path.join(BASE_DIR, f"token_{raw_md5}.json"),
    })
    return secure_path, legacy_dpapi_paths, legacy_json_paths


def save_oauth_token(cred_path, creds):
    secure_path, legacy_dpapi_paths, legacy_json_paths = _token_paths(cred_path, create_dir=True)
    raw_bytes = creds.to_json().encode("utf-8")
    enc_bytes = dpapi_protect(raw_bytes)
    with open(secure_path, "wb") as f:
        f.write(enc_bytes)
    if sys.platform != "win32":
        try:
            os.chmod(secure_path, 0o600)
        except Exception:
            pass
    for lp in legacy_dpapi_paths + legacy_json_paths:
        if lp != secure_path and os.path.exists(lp):
            try:
                os.remove(lp)
            except Exception:
                pass


def load_oauth_token(cred_path):
    secure_path, legacy_dpapi_paths, legacy_json_paths = _token_paths(cred_path)
    if os.path.exists(secure_path):
        try:
            with open(secure_path, "rb") as f:
                raw = dpapi_unprotect(f.read()).decode("utf-8")
            return Credentials.from_authorized_user_info(json.loads(raw), SCOPES)
        except Exception:
            return None
    for dp in legacy_dpapi_paths:
        if os.path.exists(dp):
            try:
                with open(dp, "rb") as f:
                    raw = dpapi_unprotect(f.read()).decode("utf-8")
                creds = Credentials.from_authorized_user_info(json.loads(raw), SCOPES)
                save_oauth_token(cred_path, creds)
                return creds
            except Exception:
                return None
    for lp in legacy_json_paths:
        if os.path.exists(lp):
            try:
                creds = Credentials.from_authorized_user_file(lp, SCOPES)
                save_oauth_token(cred_path, creds)
                return creds
            except Exception:
                return None
    return None


def has_oauth_token(cred_path):
    secure_path, legacy_dpapi_paths, legacy_json_paths = _token_paths(cred_path)
    return (
        os.path.exists(secure_path)
        or any(os.path.exists(dp) for dp in legacy_dpapi_paths)
        or any(os.path.exists(lp) for lp in legacy_json_paths)
    )


def delete_oauth_token(cred_path):
    secure_path, legacy_dpapi_paths, legacy_json_paths = _token_paths(cred_path)
    removed = False
    for p in [secure_path] + legacy_dpapi_paths + legacy_json_paths:
        if os.path.exists(p):
            os.remove(p)
            removed = True
    return removed


def append_log_file(text):
    """将运行日志持久化写入用户私有 logs 目录（按日切分，POSIX 下严格 0600 权限）"""
    try:
        log_dir = get_log_dir(create=True)
        log_file = os.path.join(log_dir, f"backup_{datetime.datetime.now().strftime('%Y%m%d')}.log")
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {text}\n")
        if sys.platform != "win32":
            try:
                os.chmod(log_file, 0o600)
            except Exception:
                pass
        return log_file
    except Exception:
        return ""
