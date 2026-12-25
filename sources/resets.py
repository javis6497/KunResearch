# -*- coding: utf-8 -*-
"""Quota reset monitors: codex-resets.com/mcp (primary) + /zh-CN (fallback) + Google News RSS + HN Algolia."""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus

import feedparser
from bs4 import BeautifulSoup

import config
from proxy_net import EVENTS, overseas_session
from state_store import make_fingerprint

MCP_URL = "https://codex-resets.com/mcp"
ZH_CN_URL = "https://codex-resets.com/zh-CN"
GNEWS_BASE = "https://news.google.com/rss/search"
HN_API = "https://hn.algolia.com/api/v1/search_by_date"

_RESET_RULE_RE = re.compile(
    r"(reset|重置|back to 100%|quota|usage limit|rate limit|额度|恢复|banked reset|scheduled reset|upcoming|tomorrow|will reset|soon|eta)",
    re.I,
)
_UPCOMING_HINT_RE = re.compile(
    r"(tomorrow|next\s+(?:day|week|hour)|will\s+reset|going\s+to\s+reset|scheduled|upcoming|eta\b|reset\s+again|soon|tonight|later\s+today|by\s+eod|预告|即将|明天|计划|预计|将重置|即将重置|预警)",
    re.I,
)
_COMPLETED_ONLY_RE = re.compile(
    r"^\s*(?:back to 100%|reset landed|reset is done|all done|banked reset is online|done\b)",
    re.I,
)
_PRODUCT_RULE_RE = re.compile(
    r"(codex|gemini|claude|openai|anthropic|chatgpt|thsottiaux|codex-resets)",
    re.I,
)


def _parse_sse_json(raw_text: str) -> Optional[Dict[str, Any]]:
    text = (raw_text or "").strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return None
    for line in text.splitlines():
        if line.startswith("data:"):
            payload = line[5:].strip()
            if payload:
                try:
                    return json.loads(payload)
                except json.JSONDecodeError:
                    continue
    return None


def _mcp_call_tool(tool_name: str, arguments: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments or {}},
    }
    r = overseas_session.post(
        MCP_URL,
        json=body,
        headers={"Accept": "application/json, text/event-stream", "Content-Type": "application/json"},
        timeout=config.HTTP_TIMEOUT,
    )
    if r.status_code != 200:
        raise RuntimeError(f"codex-resets MCP HTTP {r.status_code}")
    rpc = _parse_sse_json(r.text)
    if not rpc or "result" not in rpc:
        raise RuntimeError("Invalid MCP SSE JSON response")
    content = rpc["result"].get("content", [])
    if not content:
        return None
    text = content[0].get("text", "")
    return json.loads(text) if text else None


def _iso_to_bjt_str(iso_str: str) -> str:
    s = (iso_str or "").strip()
    if not s:
        return ""
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(config.TZ_CN).strftime("%Y-%m-%d %H:%M (UTC+8)")
    except Exception:
        return s


def fetch_codex_resets_mcp(limit: int = 8) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Primary structured fetcher via codex-resets.com/mcp (tracks @thsottiaux / Tibo on X)."""
    # Retry once on transient network hiccup before falling back to HTML
    last_err: Optional[Exception] = None
    status_obj: Dict[str, Any] = {}
    list_obj: Dict[str, Any] = {}
    for attempt in range(2):
        try:
            status_obj = _mcp_call_tool("get_status", {}) or {}
            list_obj = _mcp_call_tool("list_resets", {"limit": limit, "order": "desc"}) or {}
            last_err = None
            break
        except Exception as e:
            last_err = e
            if attempt == 0:
                time.sleep(1.5)
    if last_err is not None:
        raise last_err
    data = status_obj.get("data", {}) if isinstance(status_obj, dict) else {}
    resets_list = list_obj.get("data", []) if isinstance(list_obj, dict) else []

    items: List[Dict[str, Any]] = []
    seen_ids = set()

    def _convert_entry(entry: Dict[str, Any], reset_kind_label: str = "") -> Optional[Dict[str, Any]]:
        if not isinstance(entry, dict):
            return None
        eid = str(entry.get("id") or "")
        src = entry.get("source") or {}
        url = src.get("url") or "https://codex-resets.com/zh-CN"
        text = (entry.get("text") or "").strip()
        rtype = reset_kind_label or str(entry.get("reset_type") or "regular")
        announced_at = str(entry.get("announced_at") or "")
        author = str(src.get("author") or "thsottiaux")
        if not eid:
            eid = make_fingerprint(f"codex:{announced_at}:{text}")
        if eid in seen_ids:
            return None
        seen_ids.add(eid)
        has_upcoming_hint = bool(_UPCOMING_HINT_RE.search(text))
        return {
            "id": eid,
            "fp": make_fingerprint(f"reset:codex:{eid}"),
            "product": "Codex",
            "title": f"[Codex {rtype}] @{author}: {text[:120]}",
            "summary": text,
            "url": url,
            "published_at": announced_at,
            "source_name": f"codex-resets.com/mcp (@{author})",
            "source_tier": "tracked_official",  # Tracked X post from official maintainer
            "raw_type": rtype,
            "is_upcoming_hint": has_upcoming_hint,
        }

    scheduled = data.get("scheduled_reset")
    if isinstance(scheduled, dict):
        sid = str(scheduled.get("id") or make_fingerprint(json.dumps(scheduled, sort_keys=True)))
        src = scheduled.get("source") or {}
        author = str(src.get("author") or "thsottiaux")
        url = str(src.get("url") or "https://codex-resets.com/zh-CN")
        text = str(scheduled.get("text") or "").strip()
        sched_for_raw = str(scheduled.get("scheduled_for") or scheduled.get("eta") or "")
        eta_bjt = _iso_to_bjt_str(sched_for_raw)
        items.append({
            "id": f"sched:{sid}",
            "fp": make_fingerprint(f"reset:codex:sched:{sid}"),
            "product": "Codex",
            "title": f"[Codex 计划重置预告/Scheduled] @{author}: {(text or eta_bjt)[:120]}",
            "summary": text or json.dumps(scheduled, ensure_ascii=False)[:400],
            "url": url,
            "published_at": str(scheduled.get("announced_at") or sched_for_raw),
            "eta": eta_bjt or sched_for_raw,
            "source_name": f"codex-resets.com/mcp (@{author} scheduled_reset)",
            "source_tier": "tracked_official",
            "raw_type": "scheduled",
            "is_upcoming_hint": True,
        })

    watch = data.get("active_watch")
    if isinstance(watch, dict):
        wid = str(watch.get("id") or make_fingerprint(json.dumps(watch, sort_keys=True)))
        items.append({
            "id": f"watch:{wid}",
            "fp": make_fingerprint(f"reset:codex:watch:{wid}"),
            "product": "Codex",
            "title": f"[Codex 重置预警/AI Watch] {str(watch.get('summary') or watch.get('text') or '')[:120]}",
            "summary": json.dumps(watch, ensure_ascii=False)[:400],
            "url": "https://codex-resets.com/zh-CN",
            "published_at": str(watch.get("updated_at") or ""),
            "source_name": "codex-resets.com/mcp (active_watch)",
            "source_tier": "community_signal",
            "raw_type": "watch",
            "is_upcoming_hint": True,
        })

    # Inspect latest_reset / list_resets ONLY so tweets that preview a future reset (e.g. "Tomorrow, we reset again") can be caught
    latest = data.get("latest_reset")
    if latest:
        conv = _convert_entry(latest)
        if conv:
            items.append(conv)

    for entry in resets_list:
        conv = _convert_entry(entry)
        if conv:
            items.append(conv)

    stats = data.get("stats") or {}
    return items, stats


def fetch_codex_resets_html_fallback() -> List[Dict[str, Any]]:
    """Fallback parser against https://codex-resets.com/zh-CN."""
    r = overseas_session.get(ZH_CN_URL, timeout=config.HTTP_TIMEOUT)
    if r.status_code != 200:
        raise RuntimeError(f"codex-resets /zh-CN HTTP {r.status_code}")
    soup = BeautifulSoup(r.text, "html.parser")
    items: List[Dict[str, Any]] = []
    seen = set()

    # Extract x.com/thsottiaux/status/<id> links with nearby text
    for a in soup.find_all("a", href=True):
        href = a["href"]
        m = re.search(r"(?:x|twitter)\.com/([^/]+)/status/(\d+)", href)
        if not m:
            continue
        author, sid = m.group(1), m.group(2)
        if sid in seen:
            continue
        seen.add(sid)
        parent_text = " ".join((a.parent.get_text(" ") if a.parent else a.get_text(" ")).split())
        items.append({
            "id": sid,
            "fp": make_fingerprint(f"reset:codex:{sid}"),
            "product": "Codex",
            "title": f"[Codex reset] @{author}: {parent_text[:120]}",
            "summary": parent_text[:400],
            "url": f"https://x.com/{author}/status/{sid}",
            "published_at": "",
            "source_name": "codex-resets.com/zh-CN (fallback)",
            "source_tier": "tracked_official",
            "raw_type": "html_fallback",
        })
        if len(items) >= 10:
            break

    # Also capture JSON-LD headline if no links were extracted
    if not items:
        for sc in soup.find_all("script", type="application/ld+json"):
            raw = (sc.string or "").strip()
            if not raw:
                continue
            if "reset" in raw.lower():
                items.append({
                    "id": make_fingerprint(raw[:300]),
                    "fp": make_fingerprint(f"reset:codex:ld:{raw[:200]}"),
                    "product": "Codex",
                    "title": "codex-resets.com/zh-CN 状态更新",
                    "summary": raw[:300],
                    "url": ZH_CN_URL,
                    "published_at": "",
                    "source_name": "codex-resets.com/zh-CN (ld+json)",
                    "source_tier": "tracked_official",
                    "raw_type": "html_ld",
                })
                break
    return items


def fetch_reset_rss_candidates() -> List[Dict[str, Any]]:
    """Zero-cost Google News RSS search for Codex/Gemini/Claude reset signals."""
    items: List[Dict[str, Any]] = []
    for q in config.RESET_RSS_QUERIES:
        url = f"{GNEWS_BASE}?q={quote_plus(q)}&hl=en-US&gl=US&ceid=US:en"
        try:
            r = overseas_session.get(url, timeout=config.HTTP_TIMEOUT)
            if r.status_code != 200:
                continue
            feed = feedparser.parse(r.text)
            for entry in feed.entries[:8]:
                title = (entry.get("title") or "").strip()
                link = (entry.get("link") or "").strip()
                summary = re.sub(r"<[^>]+>", " ", entry.get("summary") or "").strip()
                blob = f"{title} {summary}"
                if not (_PRODUCT_RULE_RE.search(blob) and _RESET_RULE_RE.search(blob)):
                    continue
                pub = entry.get("published") or ""
                src = ""
                if isinstance(entry.get("source"), dict):
                    src = entry["source"].get("title", "")
                items.append({
                    "id": make_fingerprint(link or title),
                    "fp": make_fingerprint(f"reset:rss:{title}"),
                    "product": _guess_product(blob),
                    "title": title,
                    "summary": summary[:350],
                    "url": link,
                    "published_at": pub,
                    "source_name": src or "Google News RSS",
                    "source_tier": "community_rss",
                    "raw_type": "rss",
                })
        except Exception as e:
            EVENTS.warn("resets", f"RSS err ({q[:28]}): {type(e).__name__}")
    return items


def fetch_hn_reset_candidates() -> List[Dict[str, Any]]:
    """Hacker News Algolia JSON search for fresh (last 48h) quota/reset discussions."""
    items: List[Dict[str, Any]] = []
    cutoff = int(time.time()) - 48 * 3600
    for q in ("codex reset", "claude usage limit reset", "gemini quota reset"):
        try:
            r = overseas_session.get(
                HN_API,
                params={
                    "query": q,
                    "tags": "story",
                    "hitsPerPage": 5,
                    "numericFilters": f"created_at_i>{cutoff}",
                },
                timeout=config.HTTP_TIMEOUT,
            )
            if r.status_code != 200:
                continue
            hits = r.json().get("hits", [])
            for h in hits:
                title = (h.get("title") or "").strip()
                obj_id = str(h.get("objectID") or "")
                url = h.get("url") or f"https://news.ycombinator.com/item?id={obj_id}"
                created = h.get("created_at") or ""
                if not (_PRODUCT_RULE_RE.search(title) and _RESET_RULE_RE.search(title)):
                    continue
                items.append({
                    "id": f"hn:{obj_id}",
                    "fp": make_fingerprint(f"reset:hn:{obj_id or title}"),
                    "product": _guess_product(title),
                    "title": title,
                    "summary": f"HN ({h.get('points', 0)} pts, {h.get('num_comments', 0)} comments)",
                    "url": url,
                    "published_at": created,
                    "source_name": "Hacker News",
                    "source_tier": "community_rss",
                    "raw_type": "hn",
                })
        except Exception as e:
            EVENTS.warn("resets", f"HN err ({q}): {type(e).__name__}")
    return items


def _guess_product(text: str) -> str:
    low = text.lower()
    if "codex" in low or "thsottiaux" in low:
        return "Codex"
    if "gemini" in low:
        return "Gemini"
    if "claude" in low or "anthropic" in low:
        return "Claude"
    return "AI"


def fetch_codex_only_candidates() -> Dict[str, Any]:
    """Fast lightweight poll strictly against codex-resets.com/mcp (@thsottiaux)."""
    codex_items: List[Dict[str, Any]] = []
    stats: Dict[str, Any] = {}
    backend = "mcp"
    try:
        codex_items, stats = fetch_codex_resets_mcp(limit=6)
    except Exception as e:
        EVENTS.warn("resets", f"Fast MCP poll err: {type(e).__name__}: {e}")
        backend = "unavailable"
    upcoming_codex = [it for it in codex_items if it.get("raw_type") in ("scheduled", "watch")]
    last_completed = next((it for it in codex_items if it.get("raw_type") in ("regular", "banked")), None)
    return {
        "backend": backend,
        "stats": stats,
        "codex_upcoming": upcoming_codex,
        "codex_latest": last_completed,
        "items": codex_items,
    }


def fetch_all_reset_candidates() -> Dict[str, Any]:
    """Combined fetcher returning codex_items, stats, rss_items, hn_items, and active backend."""
    codex_items: List[Dict[str, Any]] = []
    stats: Dict[str, Any] = {}
    backend = "mcp"
    try:
        codex_items, stats = fetch_codex_resets_mcp(limit=10)
    except Exception as e:
        EVENTS.warn("resets", f"MCP failed, falling back to /zh-CN: {e}")
        backend = "zh-CN-fallback"
        try:
            codex_items = fetch_codex_resets_html_fallback()
        except Exception as e2:
            EVENTS.error("resets", f"/zh-CN fallback failed: {e2}")
            backend = "unavailable"

    rss_items = fetch_reset_rss_candidates()
    hn_items = fetch_hn_reset_candidates()
    # Deduplicate by fp preserving order
    merged: List[Dict[str, Any]] = []
    seen_fp = set()
    for it in codex_items + rss_items + hn_items:
        if it["fp"] in seen_fp:
            continue
        seen_fp.add(it["fp"])
        merged.append(it)
    upcoming_codex = [it for it in codex_items if it.get("raw_type") in ("scheduled", "watch")]
    last_completed = next((it for it in codex_items if it.get("raw_type") in ("regular", "banked", "html_fallback")), None)
    return {
        "backend": backend,
        "stats": stats,
        "codex_upcoming": upcoming_codex,
        "codex_latest": last_completed,
        "items": merged,
    }


def format_reset_status_snapshot(payload: Dict[str, Any]) -> str:
    """Format a quick live overview for manual '查reset' queries (preview-focused)."""
    backend = payload.get("backend", "unknown")
    stats = payload.get("stats") or {}
    upcoming = payload.get("codex_upcoming") or []
    latest = payload.get("codex_latest")
    lines = [
        "### 额度重置「预告」实时查询",
        f"- 告警模式：**仅提醒未来即将重置（预告/计划/预警）**，已完成重置不提醒",
        f"- Codex 监控源：`{backend}`",
    ]
    if upcoming:
        lines.append("\n**⚠️ 当前检测到待执行预告 / 预警：**")
        for u in upcoming:
            tag = "计划重置(Scheduled)" if u.get("raw_type") == "scheduled" else "AI 预警(Watch)"
            lines.append(f"- [{tag}] {u.get('summary', '')[:240]} | [查看]({u.get('url')})")
    else:
        lines.append("- **Codex 当前预告**：暂无待执行的 `scheduled_reset` 或 `active_watch`。")
    if latest:
        pub = latest.get("published_at") or "未知时间"
        lines.append(f"- *历史参考（不提醒）*：上次已重置于 `{pub}`")
    if stats:
        lines.append(
            f"- 统计：累计 `{stats.get('total', '?')}` 次 | 距上次 `{stats.get('days_since_last', '?')}` 天 | 平均间隔 `{stats.get('avg_interval_days', '?')}` 天"
        )
    others = [it for it in payload.get("items", []) if it.get("raw_type") in ("rss", "hn") and _UPCOMING_HINT_RE.search(f"{it.get('title','')} {it.get('summary','')}")][:6]
    if others:
        lines.append("\n**近 24–48h 含预告特征的社区/资讯线索（Gemini / Claude / Codex）**：")
        for it in others:
            lines.append(f"- [{it['product']} | 社区/聚合] [{it['title'][:90]}]({it['url']})（{it['source_name']}）")
    else:
        lines.append("- 近 24–48h 暂未检测到 Gemini / Claude 的重置预告线索。")
    return "\n".join(lines)
