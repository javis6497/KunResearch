# -*- coding: utf-8 -*-
"""In-memory webpage article reader & YouTube transcript extractor (ZERO disk persistence)."""
from __future__ import annotations

import re
from typing import Optional, Tuple

from bs4 import BeautifulSoup

import config
from proxy_net import EVENTS, overseas_session

_YT_ID_RE = re.compile(
    r"(?:youtube\.com/(?:watch\?[^ \n]*v=|shorts/|live/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})",
    re.I,
)
_URL_RE = re.compile(r"(https?://[^\s<>\"'\)\]]+)", re.I)


def extract_youtube_id(text: str) -> Optional[str]:
    m = _YT_ID_RE.search(text or "")
    return m.group(1) if m else None


def extract_general_url(text: str) -> Optional[str]:
    """Return first http(s) URL that is NOT arXiv, GitHub repo, or YouTube."""
    for m in _URL_RE.finditer(text or ""):
        u = m.group(1).rstrip(".,;!?，。；！？")
        low = u.lower()
        if any(skip in low for skip in ("arxiv.org/", "github.com/", "youtube.com/", "youtu.be/")):
            continue
        return u
    return None


def fetch_youtube_transcript(url_or_id: str) -> Tuple[str, str, str]:
    """Fetch YouTube title and transcript strictly in memory. Returns (title, text, url)."""
    vid = extract_youtube_id(url_or_id) or (url_or_id.strip() if re.fullmatch(r"[A-Za-z0-9_-]{11}", url_or_id.strip()) else None)
    if not vid:
        return "", "", ""
    watch_url = f"https://www.youtube.com/watch?v={vid}"

    # 1. Fetch video title in memory
    title = f"YouTube Video ({vid})"
    try:
        r = overseas_session.get(watch_url, timeout=15)
        if r.status_code == 200:
            m = re.search(r"<title>(.*?)</title>", r.text, re.S | re.I)
            if m:
                title = " ".join(m.group(1).replace("- YouTube", "").split())
    except Exception as e:
        EVENTS.warn("web_reader", f"YT title err: {type(e).__name__}")

    # 2. Fetch transcript via youtube-transcript-api (supports both v1.x and v0.6.x)
    langs = ["zh-Hans", "zh-CN", "zh", "zh-Hant", "en", "en-US"]
    transcript_text = ""
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
        proxies = {"http": config.PROXY_URL, "https": config.PROXY_URL} if config.PROXY_URL else None

        entries = None
        if hasattr(YouTubeTranscriptApi, "fetch"):
            try:
                from youtube_transcript_api.proxies import GenericProxyConfig
                api = YouTubeTranscriptApi(
                    proxy_config=GenericProxyConfig(http_url=config.PROXY_URL, https_url=config.PROXY_URL)
                ) if config.PROXY_URL else YouTubeTranscriptApi()
            except Exception:
                api = YouTubeTranscriptApi()
            fetched = api.fetch(vid, languages=langs)
            entries = [{"start": getattr(s, "start", 0), "text": getattr(s, "text", "")} for s in fetched]
        elif hasattr(YouTubeTranscriptApi, "get_transcript"):
            entries = YouTubeTranscriptApi.get_transcript(vid, languages=langs, proxies=proxies)

        if entries:
            lines = []
            total = 0
            for idx, seg in enumerate(entries):
                txt = " ".join(str(seg.get("text", "")).split())
                if not txt:
                    continue
                if idx % 10 == 0:
                    sec = int(float(seg.get("start", 0)))
                    ts_tag = f"[{sec // 60:02d}:{sec % 60:02d}] "
                else:
                    ts_tag = ""
                line = ts_tag + txt
                lines.append(line)
                total += len(line)
                if total >= config.WEB_READER_MAX_CHARS:
                    break
            transcript_text = "\n".join(lines)
    except Exception as e:
        EVENTS.warn("web_reader", f"YT transcript err ({vid}): {type(e).__name__}: {str(e)[:120]}")

    return title, transcript_text, watch_url


def fetch_webpage_text(url: str) -> Tuple[str, str]:
    """Fetch any webpage/blog/project-page HTML strictly in memory and extract clean article text."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    try:
        r = overseas_session.get(url, headers=headers, timeout=config.HTTP_TIMEOUT)
        if r.status_code != 200:
            EVENTS.warn("web_reader", f"Webpage HTTP {r.status_code}: {url[:60]}")
            return "", ""
        ct = r.headers.get("Content-Type", "").lower()
        if "text/html" not in ct and "application/xhtml" not in ct and "text/plain" not in ct:
            return "", ""
        if "text/plain" in ct:
            return url, r.text[: config.WEB_READER_MAX_CHARS]
        r.encoding = r.apparent_encoding or "utf-8"
        soup = BeautifulSoup(r.text, "html.parser")
        title = " ".join((soup.title.string or "").split()) if soup.title and soup.title.string else url
        for tag in soup(["script", "style", "nav", "footer", "header", "aside", "noscript", "iframe", "svg"]):
            tag.decompose()
        main_el = soup.find("article") or soup.find("main") or soup.body or soup
        text = main_el.get_text("\n")
        lines = [" ".join(ln.split()) for ln in text.splitlines()]
        lines = [ln for ln in lines if len(ln) > 2]
        cleaned = "\n".join(lines)[: config.WEB_READER_MAX_CHARS]
        return title, cleaned
    except Exception as e:
        EVENTS.warn("web_reader", f"Webpage err ({url[:50]}): {type(e).__name__}")
        return "", ""
