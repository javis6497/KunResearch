# -*- coding: utf-8 -*-
"""KunResearch main entrypoint with Windows single-instance named mutex."""
from __future__ import annotations

import ctypes
import sys
import time
from typing import Any, Dict

import config
from alert_engine import AlertEngine
from dingtalk_bot import ConversationRouter, DingTalkSender, run_stream_forever
from llm_service import LLMService
from notifiers import build_multi_notifier
from proxy_net import EVENTS, clear_process_proxy_env_for_dingtalk
from scheduler import KunResearchScheduler
from secret_store import missing_required_keys
from state_store import StateStore

MUTEX_NAME = "Global\\KunResearch_SingleInstance_Mutex_v3"
ERROR_ALREADY_EXISTS = 183


def acquire_single_instance_mutex(name: str = MUTEX_NAME):
    """Acquire Windows named mutex.

    Returns: (handle_or_none, already_exists_bool).
    """
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        return None, False
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None, True
    return handle, False


def main() -> int:
    # Ensure DingTalk Stream never picks up system/env proxy
    clear_process_proxy_env_for_dingtalk()

    missing = missing_required_keys()
    if missing:
        msg = f"[KunResearch] Missing required secrets: {', '.join(missing)}. Run setup_secrets.py first."
        try:
            if sys.stderr:
                print(msg, file=sys.stderr)
        except Exception:
            pass
        return 2

    mutex, already_exists = acquire_single_instance_mutex(MUTEX_NAME)
    if not already_exists and mutex is None:
        # Global\ namespace unavailable (e.g. non-elevated restricted session): fall back to Local\
        mutex, already_exists = acquire_single_instance_mutex("Local\\KunResearch_SingleInstance_Mutex_v3")
    if already_exists or mutex is None:
        try:
            if sys.stderr:
                print("[KunResearch] Another instance is already running. Exiting.", file=sys.stderr)
        except Exception:
            pass
        return 0

    state = StateStore()
    llm = LLMService(state)
    sender = DingTalkSender()
    notifier = build_multi_notifier(dingtalk_sender=sender, state=state)
    memory_cache: Dict[str, Any] = {}

    alerts = AlertEngine(
        state=state,
        llm=llm,
        sender=lambda md: notifier.send(md, "KunResearch 速报"),
        memory_cache=memory_cache,
    )
    scheduler = KunResearchScheduler(
        state=state,
        llm=llm,
        alerts=alerts,
        sender=lambda md, title: notifier.send(md, title),
        memory_cache=memory_cache,
        group_sender=lambda gid, md, title: sender.send_group_markdown(gid, md, title=title),
    )
    router = ConversationRouter(
        state=state,
        llm=llm,
        sender=sender,
        memory_cache=memory_cache,
        report_runners={
            "ai": scheduler.run_ai_report,
            "papers": scheduler.run_paper_report,
            "github": scheduler.run_github_report,
            "weekly": scheduler.run_weekly_report,
        },
        poll_timestamps_fn=scheduler.get_poll_timestamps,
        notifier_names=notifier.names,
    )

    scheduler.start()
    EVENTS.info("main", "KunResearch v3 booted (no .log, no PDF disk cache)")

    # Reconnect loop for DingTalk Stream stability
    while True:
        try:
            run_stream_forever(router, sender)
        except KeyboardInterrupt:
            scheduler.stop()
            break
        except Exception as e:
            EVENTS.error("main", f"Stream exited: {type(e).__name__}: {e}; retrying in 15s")
            time.sleep(15)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
