# -*- coding: utf-8 -*-
"""Free DuckDuckGo HTML web search fallback (zero API key required)."""
from __future__ import annotations

import re
from typing import Any, Dict, List
from urllib.parse import parse_qs, unquote, urlparse

from bs4 import BeautifulSoup

import config
from proxy_net import EVENTS, overseas_session

DDG_HTML_URL = "https://html.duckduckgo.com/html/"


def _unwrap_ddg_url(href: str) -> str:
    if not href:
        return ""
    if "duckduckgo.com/l/?" in href:
        qs = parse_qs(urlparse(href).query)
        uddg = qs.get("uddg", [])
        if uddg:
            return unquote(uddg[0])
    if href.startswith("//"):
        return "https:" + href
    return href


def search_duckduckgo(query: str, max_results: int = 6) -> List[Dict[str, Any]]:
    """Fetch top organic web results via DuckDuckGo HTML endpoint."""
    q = (query or "").strip()
    if not q:
        return []
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    try:
        r = overseas_session.post(DDG_HTML_URL, data={"q": q}, headers=headers, timeout=config.HTTP_TIMEOUT)
        if r.status_code != 200:
            EVENTS.warn("web_search", f"DDG HTTP {r.status_code}")
            return []
        soup = BeautifulSoup(r.text, "html.parser")
        results: List[Dict[str, Any]] = []
        for div in soup.select(".result"):
            a = div.select_one("a.result__a")
            if not a:
                continue
            title = " ".join(a.get_text(" ").split())
            url = _unwrap_ddg_url(a.get("href", ""))
            snip_el = div.select_one(".result__snippet")
            snippet = " ".join(snip_el.get_text(" ").split()) if snip_el else ""
            if not title or not url:
                continue
            results.append({"title": title, "url": url, "snippet": snippet[:280]})
            if len(results) >= max_results:
                break
        return results
    except Exception as e:
        EVENTS.warn("web_search", f"DDG error: {type(e).__name__}: {e}")
        return []
