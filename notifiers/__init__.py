# -*- coding: utf-8 -*-
"""Pluggable multi-channel notifier registry (DingTalk, Feishu, WeCom, Telegram, Discord)."""
from __future__ import annotations

from typing import Any, List, Optional

import config
from proxy_net import EVENTS


class BaseNotifier:
    name: str = "base"

    def send(self, markdown_text: str, title: str = "KunResearch") -> bool:
        raise NotImplementedError


class DingTalkPushAdapter(BaseNotifier):
    name = "dingtalk"

    def __init__(self, sender: Any, state: Any):
        self.sender = sender
        self.state = state

    def send(self, markdown_text: str, title: str = "KunResearch") -> bool:
        return bool(self.sender.send_push(markdown_text, title=title, state=self.state))


class MultiNotifier:
    """Broadcasts proactive alerts/reports to all enabled notifier channels."""

    def __init__(self, channels: List[BaseNotifier]):
        self.channels = channels

    @property
    def names(self) -> List[str]:
        return [c.name for c in self.channels]

    def send(self, markdown_text: str, title: str = "KunResearch") -> bool:
        if not self.channels:
            return False
        any_ok = False
        for ch in self.channels:
            try:
                ok = ch.send(markdown_text, title=title)
                if ok:
                    any_ok = True
                else:
                    EVENTS.warn("notifier", f"Channel '{ch.name}' returned False")
            except Exception as e:
                EVENTS.error("notifier", f"Channel '{ch.name}' err: {type(e).__name__}: {e}")
        return any_ok


def build_multi_notifier(dingtalk_sender: Any = None, state: Any = None) -> MultiNotifier:
    from notifiers.discord import DiscordNotifier
    from notifiers.feishu import FeishuNotifier
    from notifiers.telegram import TelegramNotifier
    from notifiers.wecom import WeComNotifier

    enabled = [c.strip().lower() for c in config.ENABLED_NOTIFIERS if c.strip()]
    channels: List[BaseNotifier] = []
    for name in enabled:
        if name == "dingtalk" and dingtalk_sender is not None:
            channels.append(DingTalkPushAdapter(dingtalk_sender, state))
        elif name == "feishu":
            channels.append(FeishuNotifier())
        elif name == "wecom":
            channels.append(WeComNotifier())
        elif name == "telegram":
            channels.append(TelegramNotifier())
        elif name == "discord":
            channels.append(DiscordNotifier())
    if not channels and dingtalk_sender is not None:
        channels.append(DingTalkPushAdapter(dingtalk_sender, state))
    return MultiNotifier(channels)
