# -*- coding: utf-8 -*-
"""WeCom (企业微信) robot webhook notifier (direct, bypasses local overseas proxy)."""
from __future__ import annotations

from notifiers import BaseNotifier
from notifiers.feishu import _chunk_text
from proxy_net import EVENTS, direct_session
from secret_store import get_secret


class WeComNotifier(BaseNotifier):
    name = "wecom"

    def send(self, markdown_text: str, title: str = "KunResearch") -> bool:
        webhook = get_secret("WECOM_WEBHOOK_URL")
        if not webhook:
            EVENTS.warn("wecom", "WECOM_WEBHOOK_URL not configured")
            return False
        # WeCom markdown limit is 4096 bytes (~1300 CJK chars)
        chunks = _chunk_text(markdown_text, 1200)
        if not chunks:
            return False
        for idx, ch in enumerate(chunks, 1):
            prefix = f"**{title}**\n" if idx == 1 else f"**{title} ({idx}/{len(chunks)})**\n"
            r = direct_session.post(
                webhook,
                json={"msgtype": "markdown", "markdown": {"content": prefix + ch}},
                timeout=15,
            )
            if r.status_code != 200:
                EVENTS.error("wecom", f"HTTP {r.status_code}")
                return False
            data = r.json()
            if data.get("errcode", 0) != 0:
                EVENTS.error("wecom", f"API err: {data}")
                return False
        return True
