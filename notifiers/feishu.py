# -*- coding: utf-8 -*-
"""Feishu / Lark custom bot webhook notifier (direct, bypasses local overseas proxy)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import time

from notifiers import BaseNotifier
from proxy_net import EVENTS, direct_session
from secret_store import get_secret


def _chunk_text(text: str, limit: int = 3800) -> list[str]:
    text = (text or "").strip()
    if len(text) <= limit:
        return [text] if text else []
    out, cur = [], ""
    for para in text.split("\n\n"):
        cand = f"{cur}\n\n{para}" if cur else para
        if len(cand) <= limit:
            cur = cand
        else:
            if cur:
                out.append(cur)
            cur = para[:limit]
    if cur:
        out.append(cur)
    return out


class FeishuNotifier(BaseNotifier):
    name = "feishu"

    def send(self, markdown_text: str, title: str = "KunResearch") -> bool:
        webhook = get_secret("FEISHU_WEBHOOK_URL")
        if not webhook:
            EVENTS.warn("feishu", "FEISHU_WEBHOOK_URL not configured")
            return False
        secret = get_secret("FEISHU_WEBHOOK_SECRET") or ""
        chunks = _chunk_text(markdown_text, 3800)
        if not chunks:
            return False
        for idx, ch in enumerate(chunks, 1):
            t = title if len(chunks) == 1 else f"{title} ({idx}/{len(chunks)})"
            payload: dict = {
                "msg_type": "interactive",
                "card": {
                    "header": {"title": {"tag": "plain_text", "content": t}},
                    "elements": [{"tag": "markdown", "content": ch}],
                },
            }
            if secret:
                ts = str(int(time.time()))
                sign_str = f"{ts}\n{secret}".encode("utf-8")
                sig = base64.b64encode(hmac.new(sign_str, digestmod=hashlib.sha256).digest()).decode("utf-8")
                payload["timestamp"] = ts
                payload["sign"] = sig
            r = direct_session.post(webhook, json=payload, timeout=15)
            if r.status_code != 200:
                EVENTS.error("feishu", f"HTTP {r.status_code}")
                return False
            data = r.json()
            if data.get("code", 0) != 0 and data.get("StatusCode", 0) != 0:
                EVENTS.error("feishu", f"API err: {data}")
                return False
        return True
