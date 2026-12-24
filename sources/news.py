# -*- coding: utf-8 -*-
"""AI news RSS, HuggingFace Daily Papers, local zero-cost hard filtering, and on-demand news search."""
from __future__ import annotations

import calendar
import re
from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus

import feedparser

import config
from proxy_net import EVENTS, overseas_session
from state_store import make_fingerprint

GNEWS_BASE = "https://news.google.com/rss/search"
HF_API_ENDPOINTS = (
    "https://huggingface.co/api/daily_papers",
    "https://hf-mirror.com/api/daily_papers",
)
HF_RSS_ENDPOINTS = (
    "https://huggingface.co/papers/rss",
    "https://papers.takara.ai/api/feed",
)

_OFFICIAL_SOURCE_HINTS = (
    "openai", "anthropic", "google", "deepmind", "blog.google", "huggingface",
    "techcrunch", "the verge", "reuters", "bloomberg", "wired", "ars technica",
    "venturebeat", "mit technology review", "infoq", "36kr", "机器之心", "量子位",
)


def _strip_html(text: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", text or "").split())


def parse_pub_datetime(raw_str: str = "", parsed_struct: Any = None) -> Optional[datetime]:
    """Parse RSS/ISO publish timestamp to timezone-aware UTC datetime."""
    if parsed_struct is not None:
        try:
            ts = calendar.timegm(parsed_struct)
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except Exception:
            pass
    s = (raw_str or "").strip()
    if not s:
        return None
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def is_within_hours(item: Dict[str, Any], max_hours: int = config.NEWS_MAX_AGE_HOURS, now: Optional[datetime] = None) -> bool:
    """Strictly check item publication timestamp is within max_hours (drops stale or undated items)."""
    dt = parse_pub_datetime(item.get("published_at", ""))
    if dt is None:
        return False
    cur = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    age_s = (cur - dt).total_seconds()
    # Allow tiny 10-min clock skew into the future, strictly reject older than max_hours
    return -600 <= age_s <= max_hours * 3600


def format_news_time_bjt(item: Dict[str, Any]) -> str:
    dt = parse_pub_datetime(item.get("published_at", ""))
    if dt is None:
        return "时间未知"
    return dt.astimezone(config.TZ_CN).strftime("%m-%d %H:%M")


def fetch_google_news_rss(
    query: str,
    max_items: int = 12,
    lang: str = "en-US",
    max_age_hours: Optional[int] = None,
) -> List[Dict[str, Any]]:
    gl = "CN" if lang == "zh-CN" else "US"
    ceid = "CN:zh-Hans" if lang == "zh-CN" else "US:en"
    url = f"{GNEWS_BASE}?q={quote_plus(query)}&hl={lang}&gl={gl}&ceid={ceid}"
    items: List[Dict[str, Any]] = []
    r = overseas_session.get(url, timeout=config.HTTP_TIMEOUT)
    if r.status_code != 200:
        raise RuntimeError(f"Google News RSS HTTP {r.status_code}")
    feed = feedparser.parse(r.text)
    now_utc = datetime.now(timezone.utc)
    for entry in feed.entries[: max_items * 2]:
        title = _strip_html(entry.get("title") or "")
        link = (entry.get("link") or "").strip()
        summary = _strip_html(entry.get("summary") or "")
        pub_raw = entry.get("published") or ""
        pub_dt = parse_pub_datetime(pub_raw, entry.get("published_parsed"))
        pub_iso = pub_dt.isoformat() if pub_dt else pub_raw
        src = ""
        if isinstance(entry.get("source"), dict):
            src = entry["source"].get("title", "")
        if not title or not link:
            continue
        item = {
            "fp": make_fingerprint(f"news:{title.lower()}"),
            "title": title,
            "summary": summary[:360],
            "url": link,
            "published_at": pub_iso,
            "published_bjt": pub_dt.astimezone(config.TZ_CN).strftime("%m-%d %H:%M") if pub_dt else "",
            "source": src or "Google News",
            "kind": "news",
        }
        if max_age_hours is not None and not is_within_hours(item, max_hours=max_age_hours, now=now_utc):
            continue
        items.append(item)
        if len(items) >= max_items:
            break
    return items


def fetch_ai_news_candidates(max_per_query: int = 10) -> List[Dict[str, Any]]:
    """Fetch AI news strictly within config.NEWS_MAX_AGE_HOURS (24h)."""
    all_items: List[Dict[str, Any]] = []
    seen_fp = set()
    for q in config.NEWS_RSS_QUERIES:
        # Force RSS query window to when:1d to avoid pulling multi-day-old articles
        strict_q = re.sub(r"\bwhen:\d+[dh]\b", "when:1d", q)
        if "when:" not in strict_q:
            strict_q = f"{strict_q} when:1d"
        try:
            batch = fetch_google_news_rss(
                strict_q,
                max_items=max_per_query,
                max_age_hours=config.NEWS_MAX_AGE_HOURS,
            )
            for it in batch:
                if it["fp"] in seen_fp:
                    continue
                seen_fp.add(it["fp"])
                all_items.append(it)
        except Exception as e:
            EVENTS.warn("news", f"RSS fetch failed ({q[:26]}): {type(e).__name__}")
    # Sort newest first
    all_items.sort(key=lambda x: x.get("published_at") or "", reverse=True)
    return all_items


def search_news(query: str, max_results: int = 8) -> List[Dict[str, Any]]:
    """On-demand live news search via Google News RSS."""
    has_cjk = bool(re.search(r"[\u4e00-\u9fff]", query))
    lang = "zh-CN" if has_cjk else "en-US"
    q = f"{query} when:7d" if "when:" not in query else query
    return fetch_google_news_rss(q, max_items=max_results, lang=lang)


def local_news_score(
    item: Dict[str, Any],
    cross_source_counts: Counter,
    preferences: Optional[Dict[str, Dict[str, float]]] = None,
) -> Tuple[float, List[str]]:
    """Zero-cost local hard filter before invoking FAST_MODEL (incorporating user feedback preferences)."""
    title = item.get("title", "").lower()
    summary = item.get("summary", "").lower()
    source = item.get("source", "").lower()
    blob = f"{title} {summary}"

    score = 0.0
    reasons: List[str] = []

    if any(h in source for h in _OFFICIAL_SOURCE_HINTS):
        score += 2.0
        reasons.append("权威源")

    brand_hits = [k for k in config.AI_BRAND_KEYWORDS if k in blob]
    if brand_hits:
        score += min(3.0, 1.5 + 0.5 * len(brand_hits))
        reasons.append(f"品牌:{','.join(brand_hits[:2])}")

    burst_hits = [k for k in config.AI_BURST_KEYWORDS if k in blob]
    if burst_hits:
        score += min(3.0, 1.0 + 0.7 * len(burst_hits))
        reasons.append(f"动作:{','.join(burst_hits[:2])}")

    topic_hits = [k for k in config.S_TIER_KEYWORDS + config.A_TIER_KEYWORDS if k in blob]
    if topic_hits:
        score += min(2.5, 1.2 * len(topic_hits))
        reasons.append(f"方向:{','.join(topic_hits[:2])}")

    # Cross-source mention boost using first 3 significant tokens
    tokens = _event_signature_tokens(title)
    if tokens and cross_source_counts.get(tokens[0], 0) >= 2:
        score += 1.5
        reasons.append("多源提及")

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

    return round(max(0.0, score), 2), reasons


def _event_signature_tokens(title: str) -> List[str]:
    stop = {"the", "and", "for", "with", "that", "this", "from", "new", "ai", "how", "why", "into", "over"}
    words = re.findall(r"[a-z0-9]{4,}", title.lower())
    return [w for w in words if w not in stop][:4]


def filter_news_candidates(
    items: List[Dict[str, Any]],
    min_local_score: float = 4.0,
    preferences: Optional[Dict[str, Dict[str, float]]] = None,
) -> List[Dict[str, Any]]:
    tok_counts: Counter = Counter()
    for it in items:
        for tok in set(_event_signature_tokens(it.get("title", ""))):
            tok_counts[tok] += 1
    passed = []
    for it in items:
        sc, reasons = local_news_score(it, tok_counts, preferences=preferences)
        if sc >= min_local_score:
            copied = dict(it)
            copied["local_score"] = sc
            copied["local_reasons"] = reasons
            passed.append(copied)
    passed.sort(key=lambda x: x["local_score"], reverse=True)
    return passed


def fetch_hf_daily_papers(limit: int = 15) -> List[Dict[str, Any]]:
    """Fetch HuggingFace Daily Papers via JSON API (with hf-mirror fallback), then RSS fallbacks."""
    # 1. JSON API (richer upvotes/authors metadata)
    for api_url in HF_API_ENDPOINTS:
        try:
            r = overseas_session.get(api_url, timeout=15)
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, list) and data:
                    out: List[Dict[str, Any]] = []
                    for entry in data[:limit]:
                        paper = entry.get("paper") or {}
                        pid = str(paper.get("id") or "").strip()
                        title = _strip_html(paper.get("title") or entry.get("title") or "")
                        abstract = _strip_html(paper.get("summary") or entry.get("summary") or "")
                        upvotes = int(paper.get("upvotes") or entry.get("numComments") or 0)
                        if not title:
                            continue
                        url = f"https://arxiv.org/abs/{pid}" if pid else f"https://huggingface.co/papers/{pid}"
                        out.append({
                            "fp": make_fingerprint(f"paper:{pid or title}"),
                            "arxiv_id": pid,
                            "title": title,
                            "summary": abstract[:700],
                            "url": url,
                            "published_at": str(entry.get("publishedAt") or ""),
                            "source": f"HF Daily Papers (▲{upvotes})",
                            "upvotes": upvotes,
                            "kind": "paper",
                        })
                    if out:
                        return out
        except Exception as e:
            EVENTS.warn("news", f"HF API ({api_url}) failed: {type(e).__name__}")

    # 2. RSS fallback
    for rss_url in HF_RSS_ENDPOINTS:
        try:
            r = overseas_session.get(rss_url, timeout=15)
            if r.status_code == 200:
                feed = feedparser.parse(r.text)
                out = []
                for entry in feed.entries[:limit]:
                    title = _strip_html(entry.get("title") or "")
                    link = (entry.get("link") or "").strip()
                    m = re.search(r"(\d{4}\.\d{4,5})", link)
                    pid = m.group(1) if m else ""
                    out.append({
                        "fp": make_fingerprint(f"paper:{pid or title}"),
                        "arxiv_id": pid,
                        "title": title,
                        "summary": _strip_html(entry.get("summary") or "")[:700],
                        "url": f"https://arxiv.org/abs/{pid}" if pid else link,
                        "published_at": entry.get("published") or "",
                        "source": "HF Papers RSS",
                        "upvotes": 0,
                        "kind": "paper",
                    })
                if out:
                    return out
        except Exception as e:
            EVENTS.warn("news", f"HF RSS ({rss_url}) failed: {type(e).__name__}")
    return []
