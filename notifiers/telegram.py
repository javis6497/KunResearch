# -*- coding: utf-8 -*-
"""Telegram Bot API notifier (routed via overseas_session proxy)."""
from __future__ import annotations

from notifiers import BaseNotifier
from notifiers.feishu import _chunk_text
from proxy_net import EVENTS, overseas_session
from secret_store import get_secret


class TelegramNotifier(BaseNotifier):
    name = "telegram"

    def send(self, markdown_text: str, title: str = "KunResearch") -> bool:
        token = get_secret("TELEGRAM_BOT_TOKEN")
        chat_id = get_secret("TELEGRAM_CHAT_ID")
        if not token or not chat_id:
            EVENTS.warn("telegram", "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not configured")
            return False
        chunks = _chunk_text(markdown_text, 3900)
        if not chunks:
            return False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        for idx, ch in enumerate(chunks, 1):
            head = f"{title}\n\n" if idx == 1 else f"{title} ({idx}/{len(chunks)})\n\n"
            r = overseas_session.post(
                url,
                json={"chat_id": chat_id, "text": head + ch, "disable_web_page_preview": True},
                timeout=15,
            )
            if r.status_code != 200 or not r.json().get("ok"):
                EVENTS.error("telegram", f"HTTP {r.status_code}: {r.text[:140]}")
                return False
        return True
