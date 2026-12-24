# -*- coding: utf-8 -*-
"""arXiv API fetcher (strict 1 req/3s throttle, smart window, ETag/If-Modified-Since) + in-memory full-text reader."""
from __future__ import annotations

import io
import re
import threading
import time
from datetime import datetime, timezone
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


def parse_paper_datetime(raw_str: str) -> Optional[datetime]:
    s = (raw_str or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    m = re.search(r"(\d{4}-\d{2}-\d{2})", s)
    if m:
        try:
            return datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except Exception:
            return None
    return None


def paper_age_days(paper: Dict[str, Any], now: Optional[datetime] = None) -> Optional[float]:
    dt = parse_paper_datetime(paper.get("published_at") or paper.get("updated_at") or "")
    if dt is None:
        return None
    cur = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return (cur - dt).total_seconds() / 86400.0


def format_paper_date(paper: Dict[str, Any]) -> str:
    dt = parse_paper_datetime(paper.get("published_at") or paper.get("updated_at") or "")
    if dt is None:
        return "日期未知"
    return dt.strftime("%Y-%m-%d")


def is_paper_within_days(paper: Dict[str, Any], max_days: int = config.PAPER_MAX_AGE_DAYS, now: Optional[datetime] = None) -> bool:
    age = paper_age_days(paper, now=now)
    if age is None:
        return True  # keep undated HF items rather than silently dropping
    return age <= max_days


def fetch_arxiv_papers(
    max_per_query: int = 8,
    use_cache_headers: bool = True,
    max_age_days: int = config.PAPER_MAX_AGE_DAYS,
) -> List[Dict[str, Any]]:
    """Fetch recent S/A-tier papers across configured query groups, keeping papers within max_age_days."""
    results: List[Dict[str, Any]] = []
    seen_fp = set()
    now_utc = datetime.now(timezone.utc)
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
                if max_age_days and not is_paper_within_days(p, max_days=max_age_days, now=now_utc):
                    continue
                seen_fp.add(p["fp"])
                results.append(p)
        except Exception as e:
            EVENTS.warn("arxiv", f"Fetch err: {type(e).__name__}")
    results.sort(key=lambda x: x.get("published_at") or "", reverse=True)
    return results


def search_arxiv(query: str, max_results: int = 6, prefer_recent_days: int = config.PAPER_MAX_AGE_DAYS) -> List[Dict[str, Any]]:
    """On-demand live arXiv search prioritizing papers published within the last 2 years."""
    q = f"all:{query}" if "all:" not in query and "ti:" not in query else query
    # Fetch slightly more sorted by submittedDate so recent 2-year papers surface first
    url = (
        f"{ARXIV_API_URL}?search_query={quote(q)}"
        f"&sortBy=submittedDate&sortOrder=descending&max_results={min(max(max_results * 2, 12), 20)}"
    )
    r = _arxiv_throttled_get(url)
    if r.status_code != 200:
        raise RuntimeError(f"arXiv HTTP {r.status_code}")
    all_hits = _parse_arxiv_feed(r.text)
    now_utc = datetime.now(timezone.utc)
    recent = [p for p in all_hits if is_paper_within_days(p, max_days=prefer_recent_days, now=now_utc)]
    chosen = recent if recent else all_hits
    return chosen[:max_results]


def local_paper_score(
    paper: Dict[str, Any],
    now: Optional[datetime] = None,
    preferences: Optional[Dict[str, Dict[str, float]]] = None,
) -> Tuple[float, List[str]]:
    """Zero-cost keyword relevance + recency + feedback score favoring fresh S-tier papers (last 2 years)."""
    blob = f"{paper.get('title', '')} {paper.get('summary', '')}".lower()
    score = 0.0
    reasons: List[str] = []

    s_hits = [k for k in config.S_TIER_KEYWORDS if k in blob]
    if s_hits:
        score += min(6.5, 2.5 + 1.3 * len(s_hits))
        reasons.append(f"S级:{','.join(s_hits[:3])}")

    a_hits = [k for k in config.A_TIER_KEYWORDS if k in blob]
    if a_hits:
        score += min(2.5, 1.0 + 0.5 * len(a_hits))
        reasons.append(f"A级:{','.join(a_hits[:2])}")

    if any(k in blob for k in ("github.com", "code is available", "open-source", "open source", "project page", "dataset")):
        score += 1.0
        reasons.append("含代码/数据")

    upvotes = int(paper.get("upvotes") or 0)
    if upvotes >= 30:
        score += 1.2
        reasons.append(f"HF高热▲{upvotes}")
    elif upvotes >= 10:
        score += 0.6

    # Recency boost / stale penalty (prefer last 2 years, especially newly published!)
    age = paper_age_days(paper, now=now)
    if age is not None:
        if age <= 7:
            score += 2.0
            reasons.append("本周新发")
        elif age <= 30:
            score += 1.2
            reasons.append("近1月新发")
        elif age <= 180:
            score += 0.6
            reasons.append("近半年")
        elif age > config.PAPER_MAX_AGE_DAYS:
            score -= 3.0
            reasons.append("超2年")

    if preferences:
        boost_map = preferences.get("boost") or {}
        mute_map = preferences.get("mute") or {}
        b_add = sum(float(w) * 0.8 for term, w in boost_map.items() if term in blob)
        m_sub = sum(float(w) * 1.2 for term, w in mute_map.items() if term in blob)
        if b_add > 0:
            score += min(2.5, b_add)
            reasons.append("偏好加权")
        if m_sub > 0:
            score -= min(4.0, m_sub)
            reasons.append("偏好降权")

    return round(max(0.0, min(10.0, score)), 2), reasons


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
