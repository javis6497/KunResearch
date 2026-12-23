# -*- coding: utf-8 -*-
"""arXiv API fetcher (strict 1 req/3s throttle, smart window, ETag/If-Modified-Since) + in-memory full-text reader."""
from __future__ import annotations

import io
import re
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import feedparser
from bs4 import BeautifulSoup
from pypdf import PdfReader

import config
from proxy_net import EVENTS, overseas_session
from state_store import make_fingerprint

ARXIV_API_URL = "https://export.arxiv.org/api/query"
_ARXIV_LOCK = threading.Lock()
_LAST_ARXIV_CALL_TS = 0.0
_CACHE_HEADERS: Dict[str, Dict[str, str]] = {}  # query -> {"etag": ..., "last_mod": ...}

_ARXIV_ID_RE = re.compile(r"(?:arxiv\.org/(?:abs|pdf|html)/)?(\d{4}\.\d{4,5})(v\d+)?", re.I)


def extract_arxiv_id(text: str) -> Optional[str]:
    m = _ARXIV_ID_RE.search(text or "")
    return m.group(1) if m else None


def _arxiv_throttled_get(url: str, extra_headers: Optional[Dict[str, str]] = None, timeout: int = 25):
    """Global single-connection throttle ensuring >= 3.2s gap between ANY two arXiv requests."""
    global _LAST_ARXIV_CALL_TS
    with _ARXIV_LOCK:
        now = time.monotonic()
        wait = config.ARXIV_MIN_REQUEST_GAP - (now - _LAST_ARXIV_CALL_TS)
        if wait > 0:
            time.sleep(wait)
        hdrs = {"User-Agent": config.USER_AGENT}
        if extra_headers:
            hdrs.update(extra_headers)
        for attempt in range(3):
            r = overseas_session.get(url, headers=hdrs, timeout=timeout)
            _LAST_ARXIV_CALL_TS = time.monotonic()
            if r.status_code in (429, 500, 502, 503, 504):
                backoff = min(20, 4 * (2 ** attempt))
                EVENTS.warn("arxiv", f"HTTP {r.status_code}, backoff {backoff}s")
                time.sleep(backoff)
                continue
            return r
        return r


def is_arxiv_release_window(now: Optional[datetime] = None) -> bool:
    """Mon-Fri 08:45-11:15 Beijing time (UTC+8)."""
    dt = (now or datetime.now(config.TZ_CN)).astimezone(config.TZ_CN)
    if dt.weekday() >= 5:
        return False
    hm = dt.hour * 60 + dt.minute
    return (8 * 60 + 45) <= hm <= (11 * 60 + 15)


def should_use_day_poll(now: Optional[datetime] = None) -> bool:
    dt = (now or datetime.now(config.TZ_CN)).astimezone(config.TZ_CN)
    return 7 <= dt.hour <= 22


def _parse_arxiv_feed(xml_text: str) -> List[Dict[str, Any]]:
    feed = feedparser.parse(xml_text)
    papers: List[Dict[str, Any]] = []
    for entry in feed.entries:
        raw_id = entry.get("id") or ""
        aid = extract_arxiv_id(raw_id) or ""
        title = " ".join((entry.get("title") or "").split())
        abstract = " ".join((entry.get("summary") or "").split())
        authors = [a.get("name", "") for a in entry.get("authors", [])[:6]]
        pub = entry.get("published") or ""
        upd = entry.get("updated") or pub
        url = f"https://arxiv.org/abs/{aid}" if aid else raw_id
        if not title:
            continue
        papers.append({
            "fp": make_fingerprint(f"paper:{aid or title}"),
            "arxiv_id": aid,
            "title": title,
            "summary": abstract,
            "authors": ", ".join(authors),
            "url": url,
            "published_at": pub,
            "updated_at": upd,
            "source": "arXiv",
            "kind": "paper",
        })
    return papers


def fetch_arxiv_papers(max_per_query: int = 8, use_cache_headers: bool = True) -> List[Dict[str, Any]]:
    """Fetch recent S/A-tier papers across configured query groups."""
    results: List[Dict[str, Any]] = []
    seen_fp = set()
    for q in config.ARXIV_QUERIES:
        url = (
            f"{ARXIV_API_URL}?search_query={quote(q)}"
            f"&sortBy=submittedDate&sortOrder=descending&max_results={max_per_query}"
        )
        hdrs: Dict[str, str] = {}
        if use_cache_headers and q in _CACHE_HEADERS:
            c = _CACHE_HEADERS[q]
            if c.get("etag"):
                hdrs["If-None-Match"] = c["etag"]
            if c.get("last_mod"):
                hdrs["If-Modified-Since"] = c["last_mod"]
        try:
            r = _arxiv_throttled_get(url, extra_headers=hdrs)
            if r.status_code == 304:
                continue
            if r.status_code != 200:
                EVENTS.warn("arxiv", f"Query HTTP {r.status_code}")
                continue
            if use_cache_headers:
                _CACHE_HEADERS[q] = {
                    "etag": r.headers.get("ETag", ""),
                    "last_mod": r.headers.get("Last-Modified", ""),
                }
            for p in _parse_arxiv_feed(r.text):
                if p["fp"] in seen_fp:
                    continue
                seen_fp.add(p["fp"])
                results.append(p)
        except Exception as e:
            EVENTS.warn("arxiv", f"Fetch err: {type(e).__name__}")
    return results


def search_arxiv(query: str, max_results: int = 6) -> List[Dict[str, Any]]:
    """On-demand live arXiv search."""
    q = f"all:{query}" if "all:" not in query and "ti:" not in query else query
    url = (
        f"{ARXIV_API_URL}?search_query={quote(q)}"
        f"&sortBy=relevance&sortOrder=descending&max_results={min(max_results, 15)}"
    )
    r = _arxiv_throttled_get(url)
    if r.status_code != 200:
        raise RuntimeError(f"arXiv HTTP {r.status_code}")
    return _parse_arxiv_feed(r.text)


def local_paper_score(paper: Dict[str, Any]) -> Tuple[float, List[str]]:
    """Zero-cost keyword relevance score favoring S-tier hand/retargeting/sim directions."""
    blob = f"{paper.get('title', '')} {paper.get('summary', '')}".lower()
    score = 0.0
    reasons: List[str] = []

    s_hits = [k for k in config.S_TIER_KEYWORDS if k in blob]
    if s_hits:
        score += min(7.0, 2.5 + 1.5 * len(s_hits))
        reasons.append(f"S级:{','.join(s_hits[:3])}")

    a_hits = [k for k in config.A_TIER_KEYWORDS if k in blob]
    if a_hits:
        score += min(3.0, 1.0 + 0.6 * len(a_hits))
        reasons.append(f"A级:{','.join(a_hits[:2])}")

    if any(k in blob for k in ("github.com", "code is available", "open-source", "open source", "project page", "dataset")):
        score += 1.0
        reasons.append("含代码/数据")

    upvotes = int(paper.get("upvotes") or 0)
    if upvotes >= 30:
        score += 1.5
        reasons.append(f"HF高热▲{upvotes}")
    elif upvotes >= 10:
        score += 0.8

    return round(min(10.0, score), 2), reasons


def fetch_arxiv_metadata(arxiv_id: str) -> Optional[Dict[str, Any]]:
    url = f"{ARXIV_API_URL}?id_list={quote(arxiv_id)}&max_results=1"
    r = _arxiv_throttled_get(url)
    if r.status_code != 200:
        return None
    items = _parse_arxiv_feed(r.text)
    return items[0] if items else None


def _clean_html_article(html_text: str) -> str:
    soup = BeautifulSoup(html_text, "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
        tag.decompose()
    article = soup.find("article") or soup.find("main") or soup.body or soup
    # Drop bibliography if huge
    for ref_sec in article.find_all("section", class_=re.compile("bibliography", re.I)):
        ref_sec.decompose()
    text = article.get_text("\n")
    lines = [" ".join(ln.split()) for ln in text.splitlines()]
    lines = [ln for ln in lines if len(ln) > 1]
    return "\n".join(lines)


def _extract_pdf_bytes_in_memory(pdf_bytes: bytes) -> str:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    chunks: List[str] = []
    total = 0
    for idx, page in enumerate(reader.pages):
        if total >= config.FULLTEXT_MAX_CHARS:
            break
        txt = page.extract_text() or ""
        if txt.strip():
            chunks.append(f"\n--- [Page {idx + 1}] ---\n{txt.strip()}")
            total += len(txt)
    return "\n".join(chunks)


def fetch_arxiv_fulltext(arxiv_id_or_url: str) -> Tuple[Optional[Dict[str, Any]], str, str]:
    """Fetch metadata + full text strictly IN MEMORY (ZERO PDF files saved to disk).

    Strategy:
      1. Metadata via arXiv API
      2. Full text via https://arxiv.org/html/<id> (cleanest)
      3. Fallback: stream PDF into memory BytesIO (<= PDF_MAX_BYTES) and parse with pypdf
      4. Fallback: abstract only
    Returns: (metadata_dict, text, mode_label)
    """
    aid = extract_arxiv_id(arxiv_id_or_url)
    if not aid:
        return None, "", "invalid_id"

    meta = fetch_arxiv_metadata(aid)
    base_url = f"https://arxiv.org/html/{aid}"

    # Try HTML version first (fast, preserves LaTeX/structure better)
    try:
        r = _arxiv_throttled_get(base_url, timeout=25)
        if r.status_code == 200 and len(r.text) > 1500 and "text/html" in r.headers.get("Content-Type", ""):
            cleaned = _clean_html_article(r.text)
            if len(cleaned) > 1200:
                return meta, cleaned[: config.FULLTEXT_MAX_CHARS], "arxiv_html_in_memory"
    except Exception as e:
        EVENTS.warn("arxiv", f"HTML fetch err for {aid}: {type(e).__name__}")

    # Fallback: stream PDF strictly into RAM (BytesIO), never touch disk!
    pdf_url = f"https://arxiv.org/pdf/{aid}.pdf"
    try:
        r = _arxiv_throttled_get(pdf_url, timeout=35)
        if r.status_code == 200:
            buf = io.BytesIO()
            total = 0
            for chunk in r.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > config.PDF_MAX_BYTES:
                    break
                buf.write(chunk)
            pdf_bytes = buf.getvalue()
            buf.close()
            if pdf_bytes.startswith(b"%PDF"):
                text = _extract_pdf_bytes_in_memory(pdf_bytes)
                if len(text) > 500:
                    return meta, text[: config.FULLTEXT_MAX_CHARS], "pdf_ram_only"
    except Exception as e:
        EVENTS.warn("arxiv", f"In-memory PDF err for {aid}: {type(e).__name__}")

    # Final fallback: abstract only
    if meta and meta.get("summary"):
        return meta, meta["summary"], "abstract_only"
    return meta, "", "unavailable"
