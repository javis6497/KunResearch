# -*- coding: utf-8 -*-
"""Network session isolation (overseas via 7897 proxy, DingTalk direct) + in-memory event buffer."""
from __future__ import annotations

import collections
import os
import socket
import threading
import time
from datetime import datetime
from typing import Deque, Dict, List, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import config


class EventRingBuffer:
    """Memory-only ring buffer for recent events/errors (NO .log files written)."""

    def __init__(self, maxlen: int = config.MEMORY_EVENT_LIMIT):
        self._buf: Deque[str] = collections.deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def add(self, level: str, module: str, message: str) -> None:
        ts = datetime.now(config.TZ_CN).strftime("%m-%d %H:%M:%S")
        clean = " ".join(str(message).split())
        if len(clean) > 180:
            clean = clean[:177] + "..."
        line = f"[{ts}] {level}/{module}: {clean}"
        with self._lock:
            self._buf.append(line)

    def info(self, module: str, message: str) -> None:
        self.add("I", module, message)

    def warn(self, module: str, message: str) -> None:
        self.add("W", module, message)

    def error(self, module: str, message: str) -> None:
        self.add("E", module, message)

    def recent(self, limit: int = 12) -> List[str]:
        with self._lock:
            items = list(self._buf)
        return items[-limit:]


EVENTS = EventRingBuffer()


def _build_retry_adapter(retries: int = 2) -> HTTPAdapter:
    retry = Retry(
        total=retries,
        connect=retries,
        read=retries,
        backoff_factor=0.6,
        status_forcelist=(502, 503, 504),
        allowed_methods=("GET", "HEAD", "POST"),
        raise_on_status=False,
    )
    return HTTPAdapter(max_retries=retry, pool_connections=8, pool_maxsize=16)


def make_overseas_session(proxy_url: Optional[str] = None) -> requests.Session:
    """Session routed through configured proxy (or direct if USE_PROXY=False), ignoring OS env vars."""
    purl = proxy_url if proxy_url is not None else config.PROXY_URL
    s = requests.Session()
    s.trust_env = False
    if purl:
        s.proxies = {"http": purl, "https": purl}
    else:
        s.proxies = {"http": None, "https": None}
    s.headers.update({"User-Agent": config.USER_AGENT})
    adapter = _build_retry_adapter(retries=1)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    return s


def make_direct_session() -> requests.Session:
    """Session forced DIRECT (bypassing all proxies) for DingTalk API."""
    s = requests.Session()
    s.trust_env = False
    s.proxies = {"http": None, "https": None}
    s.headers.update({"User-Agent": config.USER_AGENT})
    adapter = _build_retry_adapter(retries=2)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    return s


def clear_process_proxy_env_for_dingtalk() -> None:
    """Remove proxy env vars so dingtalk-stream WebSocket/HTTP never routes via 7897.

    Safe because overseas_session explicitly sets proxies with trust_env=False.
    """
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(var, None)
    os.environ["NO_PROXY"] = "*"
    os.environ["no_proxy"] = "*"


def is_proxy_port_open(host: str = "127.0.0.1", port: int = 7897, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def probe_proxy_and_dingtalk() -> Dict[str, str]:
    """Quick live health check for the '状态' command."""
    result: Dict[str, str] = {}
    if not is_proxy_port_open():
        result["proxy_port"] = "关闭 (127.0.0.1:7897 未监听)"
    else:
        t0 = time.time()
        try:
            r = overseas_session.get(f"{config.OPENAI_BASE_URL}/models", timeout=10)
            ms = int((time.time() - t0) * 1000)
            if r.status_code in (200, 401):
                result["proxy_openai"] = f"通 ({r.status_code}, {ms}ms)"
            else:
                result["proxy_openai"] = f"异常 HTTP {r.status_code} ({ms}ms)"
        except Exception as e:
            result["proxy_openai"] = f"不通 ({type(e).__name__})"
        result["proxy_port"] = "监听中 (127.0.0.1:7897)"

    t0 = time.time()
    try:
        r = direct_session.post(f"{config.DINGTALK_API_BASE}/v1.0/oauth2/accessToken", json={}, timeout=8)
        ms = int((time.time() - t0) * 1000)
        result["dingtalk_direct"] = f"直连通 (HTTP {r.status_code}, {ms}ms)"
    except Exception as e:
        result["dingtalk_direct"] = f"异常 ({type(e).__name__})"
    return result


overseas_session = make_overseas_session()
direct_session = make_direct_session()


def switch_overseas_proxy(proxy_url: str) -> None:
    overseas_session.proxies = {"http": proxy_url, "https": proxy_url}
