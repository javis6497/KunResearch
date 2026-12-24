# -*- coding: utf-8 -*-
"""Discord Webhook notifier (routed via overseas_session proxy)."""
from __future__ import annotations

from notifiers import BaseNotifier
from notifiers.feishu import _chunk_text
from proxy_net import EVENTS, overseas_session
from secret_store import get_secret


class DiscordNotifier(BaseNotifier):
    name = "discord"

    def send(self, markdown_text: str, title: str = "KunResearch") -> bool:
        webhook = get_secret("DISCORD_WEBHOOK_URL")
        if not webhook:
            EVENTS.warn("discord", "DISCORD_WEBHOOK_URL not configured")
            return False
        chunks = _chunk_text(markdown_text, 1850)
        if not chunks:
            return False
        for idx, ch in enumerate(chunks, 1):
            head = f"**{title}**\n" if idx == 1 else f"**{title} ({idx}/{len(chunks)})**\n"
            r = overseas_session.post(webhook, json={"content": (head + ch)[:2000]}, timeout=15)
            if r.status_code not in (200, 204):
                EVENTS.error("discord", f"HTTP {r.status_code}: {r.text[:140]}")
                return False
        return True
