# -*- coding: utf-8 -*-
"""Top AI/CV/Robotics conference DDL tracker (ccfddl) + OpenReview v2 search."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import yaml

import config
from proxy_net import EVENTS, overseas_session
from state_store import StateStore

CCFDDL_RAW_BASE = "https://raw.githubusercontent.com/ccfddl/ccf-deadlines/main/conference"
OPENREVIEW_SEARCH_URL = "https://api2.openreview.net/notes/search"

CONFERENCE_PATHS: Dict[str, str] = {
    "CVPR": "AI/cvpr.yml",
    "ICCV": "AI/iccv.yml",
    "ECCV": "AI/eccv.yml",
    "NEURIPS": "AI/nips.yml",
    "NIPS": "AI/nips.yml",
    "ICLR": "AI/iclr.yml",
    "ICML": "AI/icml.yml",
    "AAAI": "AI/aaai.yml",
    "IJCAI": "AI/ijcai.yml",
    "ACL": "AI/acl.yml",
    "EMNLP": "AI/emnlp.yml",
    "RSS": "AI/rss.yml",
    "CORL": "AI/corl.yml",
    "ICRA": "AI/icra.yml",
    "IROS": "AI/iros.yml",
    "SIGGRAPH": "CG/siggraph.yml",
}


def _parse_ddl_dt(ddl_str: str, tz_str: str) -> Optional[datetime]:
    s = str(ddl_str or "").strip()
    if not s or s.upper() == "TBD":
        return None
    dt = None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt)
            break
        except ValueError:
            continue
    if dt is None:
        return None
    tz_raw = str(tz_str or "AoE").strip().upper()
    if tz_raw == "AOE":
        tz = timezone(timedelta(hours=-12))
    elif tz_raw.startswith("UTC"):
        off = tz_raw.replace("UTC", "").strip()
        try:
            tz = timezone(timedelta(hours=int(off))) if off else timezone.utc
        except ValueError:
            tz = timezone.utc
    else:
        tz = timezone.utc
    return dt.replace(tzinfo=tz).astimezone(config.TZ_CN)


def fetch_conference_ddls(conf_names: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """Fetch upcoming conference deadlines from ccfddl YAML repository."""
    targets = conf_names or config.WATCHED_CONFERENCES
    now_bjt = datetime.now(config.TZ_CN)
    upcoming: List[Dict[str, Any]] = []

    for name in targets:
        key = name.strip().upper()
        rel_path = CONFERENCE_PATHS.get(key)
        if not rel_path:
            continue
        url = f"{CCFDDL_RAW_BASE}/{rel_path}"
        try:
            r = overseas_session.get(url, timeout=15)
            if r.status_code != 200:
                continue
            docs = yaml.safe_load(r.text)
            if not isinstance(docs, list) or not docs:
                continue
            entry = docs[0]
            title = str(entry.get("title") or name)
            confs = entry.get("confs") or []
            # Pick nearest future deadline (or latest known year)
            best = None
            for c in confs:
                year = c.get("year")
                tz_s = c.get("timezone", "AoE")
                link = c.get("link", "")
                place = c.get("place", "")
                for tl in (c.get("timeline") or []):
                    ddl_raw = tl.get("deadline")
                    abs_raw = tl.get("abstract_deadline")
                    dt_ddl = _parse_ddl_dt(ddl_raw, tz_s)
                    if dt_ddl and dt_ddl >= now_bjt:
                        days_left = (dt_ddl - now_bjt).total_seconds() / 86400.0
                        cand = {
                            "name": f"{title} {year}",
                            "title": title,
                            "year": year,
                            "deadline_bjt": dt_ddl.strftime("%Y-%m-%d %H:%M"),
                            "abstract_ddl": str(abs_raw or ""),
                            "days_left": round(days_left, 1),
                            "place": str(place),
                            "link": str(link),
                            "comment": str(tl.get("comment") or ""),
                        }
                        if best is None or cand["days_left"] < best["days_left"]:
                            best = cand
            if best:
                upcoming.append(best)
        except Exception as e:
            EVENTS.warn("ddl", f"ccfddl err ({name}): {type(e).__name__}")

    upcoming.sort(key=lambda x: x["days_left"])
    return upcoming


def get_due_ddl_reminders(state: StateStore, ddls: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Return DDL reminder items when a watched conference hits 30d / 7d / 1d thresholds."""
    items = ddls if ddls is not None else fetch_conference_ddls()
    alerts: List[Dict[str, Any]] = []
    for d in items:
        days = float(d["days_left"])
        for thresh in sorted(config.DDL_REMIND_DAYS):
            if 0 < days <= thresh:
                key = f"{d['name']}:{thresh}d"
                if not state.is_ddl_notified(key):
                    state.mark_ddl_notified(key)
                    alerts.append({
                        "name": d["name"],
                        "days_left": days,
                        "threshold": thresh,
                        "deadline_bjt": d["deadline_bjt"],
                        "place": d["place"],
                        "link": d["link"],
                    })
                break
    return alerts


def format_ddl_board(ddls: List[Dict[str, Any]]) -> str:
    if not ddls:
        return "暂未从 `ccfddl` 获取到未来截稿日期（部分顶会新一届日程可能尚未公布，可直接让我联网搜最新 CFP）。"
    lines = ["### 📅 关注顶会近期截稿倒计时（北京时间）"]
    for d in ddls[:12]:
        abs_note = f" | 摘要DDL: `{d['abstract_ddl']}`" if d.get("abstract_ddl") else ""
        link_txt = f" | [官网]({d['link']})" if d.get("link") else ""
        lines.append(
            f"- **{d['name']}**：剩余 **`{d['days_left']:.1f}` 天**（截稿 `{d['deadline_bjt']}`{abs_note}）{link_txt}"
        )
    return "\n".join(lines)


def search_openreview(query: str, limit: int = 6) -> List[Dict[str, Any]]:
    """Search public OpenReview v2 notes (ICLR/NeurIPS/CoRL/ICML etc.)."""
    q = (query or "").strip()
    if not q:
        return []
    r = overseas_session.get(
        OPENREVIEW_SEARCH_URL,
        params={"term": q, "source": "forum", "limit": min(limit, 12)},
        timeout=config.HTTP_TIMEOUT,
    )
    if r.status_code != 200:
        raise RuntimeError(f"OpenReview HTTP {r.status_code}")
    notes = r.json().get("notes") or []
    out: List[Dict[str, Any]] = []
    for n in notes:
        content = n.get("content") or {}
        def _val(field: str) -> str:
            v = content.get(field)
            if isinstance(v, dict):
                return str(v.get("value") or "")
            return str(v or "")

        title = _val("title").strip()
        if not title:
            continue
        forum = n.get("forum") or n.get("id") or ""
        tldr = _val("TLDR") or _val("tldr") or _val("summary") or _val("abstract")
        venue = _val("venue") or _val("venueid") or ""
        cdate = n.get("cdate") or n.get("tcdate") or 0
        pub_date = datetime.fromtimestamp(cdate / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d") if cdate else "日期未知"
        out.append({
            "title": title,
            "summary": " ".join(tldr.split())[:420],
            "venue": venue,
            "published_at": pub_date,
            "url": f"https://openreview.net/forum?id={forum}" if forum else "https://openreview.net",
            "kind": "openreview",
        })
        if len(out) >= limit:
            break
    return out
