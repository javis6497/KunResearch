# -*- coding: utf-8 -*-
"""Windows Credential Manager secret store with DPAPI per-user fallback."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import os
from typing import Dict, Optional

import config

SERVICE_NAME = "KunResearch"

REQUIRED_KEYS = (
    "OPENAI_API_KEY",
    "DINGTALK_CLIENT_ID",
    "DINGTALK_CLIENT_SECRET",
    "DINGTALK_ROBOT_CODE",
    "DINGTALK_USER_ID",
)
OPTIONAL_KEYS = (
    "GITHUB_TOKEN",
    "OPENALEX_API_KEY",
    "FEISHU_WEBHOOK_URL",
    "FEISHU_WEBHOOK_SECRET",
    "WECOM_WEBHOOK_URL",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
    "DISCORD_WEBHOOK_URL",
)
ALL_KEYS = REQUIRED_KEYS + OPTIONAL_KEYS

KEY_LABELS = {
    "OPENAI_API_KEY": "OpenAI API Key",
    "DINGTALK_CLIENT_ID": "DingTalk Client ID (AppKey)",
    "DINGTALK_CLIENT_SECRET": "DingTalk Client Secret (AppSecret)",
    "DINGTALK_ROBOT_CODE": "DingTalk RobotCode",
    "DINGTALK_USER_ID": "DingTalk USER_ID (staffId)",
    "GITHUB_TOKEN": "GitHub Read-Only Token (optional, Enter to skip)",
    "OPENALEX_API_KEY": "OpenAlex API Key (optional, Enter to skip)",
    "FEISHU_WEBHOOK_URL": "Feishu Bot Webhook URL (optional, Enter to skip)",
    "FEISHU_WEBHOOK_SECRET": "Feishu Bot Sign Secret (optional, Enter to skip)",
    "WECOM_WEBHOOK_URL": "WeCom Bot Webhook URL (optional, Enter to skip)",
    "TELEGRAM_BOT_TOKEN": "Telegram Bot Token (optional, Enter to skip)",
    "TELEGRAM_CHAT_ID": "Telegram Chat ID (optional, Enter to skip)",
    "DISCORD_WEBHOOK_URL": "Discord Webhook URL (optional, Enter to skip)",
}


# --- Windows DPAPI helpers (current-user scope, no external deps) ---
class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_encrypt(data: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_blob = _DATA_BLOB(len(data), ctypes.create_string_buffer(data, len(data)))
    out_blob = _DATA_BLOB()
    if not crypt32.CryptProtectData(ctypes.byref(in_blob), "KunResearchSecrets", None, None, None, 0, ctypes.byref(out_blob)):
        raise OSError("CryptProtectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_decrypt(data: bytes) -> bytes:
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_blob = _DATA_BLOB(len(data), ctypes.create_string_buffer(data, len(data)))
    out_blob = _DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
        raise OSError("CryptUnprotectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _read_dpapi_all() -> Dict[str, str]:
    path = config.DPAPI_SECRET_FILE
    if not path.exists():
        return {}
    try:
        raw = _dpapi_decrypt(path.read_bytes())
        obj = json.loads(raw.decode("utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def _write_dpapi_all(values: Dict[str, str]) -> None:
    payload = json.dumps(values, ensure_ascii=False).encode("utf-8")
    enc = _dpapi_encrypt(payload)
    tmp = config.DPAPI_SECRET_FILE.with_suffix(".dpapi.tmp")
    tmp.write_bytes(enc)
    os.replace(tmp, config.DPAPI_SECRET_FILE)


# --- Keyring helpers ---
def _keyring_available() -> bool:
    try:
        import keyring
        backend = keyring.get_keyring()
        name = type(backend).__name__.lower()
        return "fail" not in name and "null" not in name
    except Exception:
        return False


def get_backend_info() -> str:
    if _keyring_available():
        import keyring
        return f"keyring:{type(keyring.get_keyring()).__name__}"
    if config.DPAPI_SECRET_FILE.exists():
        return "dpapi:.secrets.dpapi"
    return "unavailable"


def get_secret(key: str, default: Optional[str] = None) -> Optional[str]:
    """Read secret from Windows Credential Manager, falling back to DPAPI file."""
    if _keyring_available():
        try:
            import keyring
            val = keyring.get_password(SERVICE_NAME, key)
            if val:
                return val.strip()
        except Exception:
            pass
    dpapi_vals = _read_dpapi_all()
    val = dpapi_vals.get(key)
    if val:
        return str(val).strip()
    return default


def set_secret(key: str, value: str, force_dpapi: bool = False) -> str:
    """Save secret to Windows Credential Manager or DPAPI fallback. Returns backend name."""
    value = value.strip()
    if not force_dpapi and _keyring_available():
        try:
            import keyring
            keyring.set_password(SERVICE_NAME, key, value)
            if keyring.get_password(SERVICE_NAME, key) == value:
                return "keyring"
        except Exception:
            pass
    vals = _read_dpapi_all()
    if value:
        vals[key] = value
    else:
        vals.pop(key, None)
    _write_dpapi_all(vals)
    return "dpapi"


def delete_secret(key: str) -> None:
    if _keyring_available():
        try:
            import keyring
            keyring.delete_password(SERVICE_NAME, key)
        except Exception:
            pass
    if config.DPAPI_SECRET_FILE.exists():
        vals = _read_dpapi_all()
        if key in vals:
            vals.pop(key, None)
            _write_dpapi_all(vals)


def has_all_required() -> bool:
    return all(bool(get_secret(k)) for k in REQUIRED_KEYS)


def missing_required_keys() -> list[str]:
    return [k for k in REQUIRED_KEYS if not get_secret(k)]


def get_active_store_label() -> str:
    """Return which backend actually holds OPENAI_API_KEY without exposing it."""
    if _keyring_available():
        try:
            import keyring
            if keyring.get_password(SERVICE_NAME, "OPENAI_API_KEY"):
                return "Windows Credential Manager (keyring)"
        except Exception:
            pass
    if _read_dpapi_all().get("OPENAI_API_KEY"):
        return "Windows DPAPI (.secrets.dpapi)"
    return "未录入"
