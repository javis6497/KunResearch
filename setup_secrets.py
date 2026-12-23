# -*- coding: utf-8 -*-
"""Interactive zero-echo credential setup + pythonw.exe read check + OpenAI /v1/models check.

NEVER prints, echoes, or logs any secret value.
"""
from __future__ import annotations

import getpass
import subprocess
import sys
from pathlib import Path

import config
import secret_store
from proxy_net import overseas_session


def _test_pythonw_can_read() -> bool:
    """Spawn pythonw.exe to verify all required secrets are readable without exposing values."""
    pyw = config.BASE_DIR / "venv" / "Scripts" / "pythonw.exe"
    if not pyw.exists():
        print("[!] 未找到 venv pythonw.exe，跳过静默进程读取测试。")
        return True
    code = (
        "import sys; sys.path.insert(0, r'" + str(config.BASE_DIR) + "'); "
        "import secret_store; "
        "sys.exit(0 if secret_store.has_all_required() else 1)"
    )
    proc = subprocess.run([str(pyw), "-c", code], capture_output=True, timeout=15)
    return proc.returncode == 0


def _list_openai_models() -> None:
    key = secret_store.get_secret("OPENAI_API_KEY")
    if not key:
        return
    print("\n--- 正在通过 127.0.0.1:7897 查询账户可用 OpenAI 模型 ---")
    try:
        r = overseas_session.get(
            f"{config.OPENAI_BASE_URL}/models",
            headers={"Authorization": f"Bearer {key}"},
            timeout=15,
        )
        if r.status_code != 200:
            print(f"[!] 查询失败 HTTP {r.status_code}（请确认 Key 有效且 7897 代理可用）")
            return
        ids = sorted(m.get("id", "") for m in r.json().get("data", []))
        chat_like = [
            mid for mid in ids
            if mid.startswith(("gpt-", "o1", "o3", "o4", "chatgpt-"))
            and not any(bad in mid for bad in ("audio", "realtime", "transcribe", "tts", "image", "search", "embed"))
        ]
        print(f"[OK] 共检测到 {len(ids)} 个模型，适合文本/推理的主要模型 ID（部分）：")
        for mid in chat_like[:40]:
            print("  -", mid)
        print(
            f"\n当前模型配置（来自 {config.ACTIVE_PROFILE_NAME}）：\n"
            f"  FAST_MODEL     = {config.FAST_MODEL!r}\n"
            f"  STANDARD_MODEL = {config.STANDARD_MODEL!r}\n"
            f"  PRO_MODEL      = {config.PRO_MODEL!r}\n"
            "如需自定义模型、代理、研究方向或订阅关键词，请复制 profile.example.json 为 profile.json 并编辑。"
        )
    except Exception as e:
        print(f"[!] 查询 /v1/models 异常：{type(e).__name__}: {e}")


def main() -> int:
    print("=== KunResearch 本地密钥安全录入工具 ===")
    print("说明：所有输入均为隐藏录入（不回显、不打印、不写入聊天记录或日志）。")
    print(f"首选后端：{secret_store.get_backend_info()}（如 pythonw 读取受限将自动回退当前用户 DPAPI 加密文件）\n")

    entered: dict[str, str] = {}
    for key in secret_store.ALL_KEYS:
        label = secret_store.KEY_LABELS[key]
        existing = bool(secret_store.get_secret(key))
        hint = " [已存在，直接回车保留]" if existing else ""
        val = getpass.getpass(f"请输入 {label}{hint}: ").strip()
        if not val:
            if existing:
                print(f"  -> 保留已有 {key}")
                continue
            if key in secret_store.REQUIRED_KEYS:
                print(f"  [!] 必填项 {key} 不能为空！")
                return 1
            print(f"  -> 跳过可选 {key}")
            continue
        entered[key] = val
        backend = secret_store.set_secret(key, val, force_dpapi=False)
        print(f"  -> 已安全保存 {key}（后端: {backend}，长度: {len(val)}）")

    print("\n--- 正在测试 pythonw.exe 静默进程读取兼容性 ---")
    if _test_pythonw_can_read():
        print(f"[OK] pythonw.exe 可正常读取全部必填凭证！（当前存储：{secret_store.get_active_store_label()}）")
    else:
        print("[!] pythonw.exe 读取 keyring 受限，正在自动回退至当前用户 DPAPI 加密文件...")
        for key in secret_store.REQUIRED_KEYS + secret_store.OPTIONAL_KEYS:
            val = entered.get(key) or secret_store.get_secret(key)
            if val:
                secret_store.set_secret(key, val, force_dpapi=True)
        if _test_pythonw_can_read():
            print("[OK] 已回退 DPAPI (.secrets.dpapi) 且验证 pythonw.exe 可正常读取！")
        else:
            print("[X] 回退 DPAPI 后仍读取失败，请检查权限。")
            return 2

    _list_openai_models()
    print("\n=== 凭证录入与校验完成 ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
