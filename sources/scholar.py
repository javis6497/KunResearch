# -*- coding: utf-8 -*-
"""Citation radar, author tracker (OpenAlex primary), and BibTeX generator (arXiv + OpenAlex)."""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import config
from proxy_net import EVENTS, overseas_session
from secret_store import get_secret
from sources import papers as paper_src
from state_store import make_fingerprint

OPENALEX_BASE = "https://api.openalex.org"
_RESOLVED_WORK_CACHE: Dict[str, Dict[str, Any]] = {}
_RESOLVED_AUTHOR_CACHE: Dict[str, Dict[str, Any]] = {}


def _oa_params(extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    params: Dict[str, Any] = {}
    if extra:
        params.update(extra)
    key = get_secret("OPENALEX_API_KEY")
    if key:
        params["api_key"] = key
    return params


def _oa_get(path: str, params: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    url = f"{OPENALEX_BASE}{path}"
    try:
        r = overseas_session.get(url, params=_oa_params(params), timeout=config.HTTP_TIMEOUT)
        if r.status_code != 200:
            EVENTS.warn("scholar", f"OpenAlex HTTP {r.status_code} ({path})")
            return None
        return r.json()
    except Exception as e:
        EVENTS.warn("scholar", f"OpenAlex err ({path}): {type(e).__name__}")
        return None


def _reconstruct_abstract(inv_idx: Optional[Dict[str, List[int]]]) -> str:
    if not isinstance(inv_idx, dict) or not inv_idx:
        return ""
    pos_word: List[tuple[int, str]] = []
    for word, positions in inv_idx.items():
        for p in positions:
            pos_word.append((int(p), str(word)))
    pos_word.sort(key=lambda x: x[0])
    return " ".join(w for _, w in pos_word)[:900]


def _work_to_item(work: Dict[str, Any], badge: str, reason_tag: str) -> Dict[str, Any]:
    oa_id = str(work.get("id") or "")
    short_id = oa_id.rsplit("/", 1)[-1] if "/" in oa_id else oa_id
    title = (work.get("display_name") or work.get("title") or "").strip()
    pub_date = str(work.get("publication_date") or work.get("publication_year") or "")
    doi = str(work.get("doi") or "")
    # Prefer arXiv link if available in locations
    url = ""
    arxiv_id = ""
    for loc in (work.get("locations") or []):
        lp = str((loc or {}).get("landing_page_url") or "")
        aid = paper_src.extract_arxiv_id(lp)
        if aid:
            arxiv_id = aid
            url = f"https://arxiv.org/abs/{aid}"
            break
    if not url:
        prim = (work.get("primary_location") or {}).get("landing_page_url") or ""
        url = str(prim or doi or oa_id)
    authors = [
        ((a.get("author") or {}).get("display_name") or "")
        for a in (work.get("authorships") or [])[:5]
    ]
    venue = str((((work.get("primary_location") or {}).get("source") or {}).get("display_name") or ""))
    abstract = _reconstruct_abstract(work.get("abstract_inverted_index"))
    return {
        "fp": make_fingerprint(f"scholar:{arxiv_id or short_id or title}"),
        "arxiv_id": arxiv_id,
        "oa_id": short_id,
        "title": title,
        "authors": ", ".join(a for a in authors if a),
        "venue": venue,
        "published_at": pub_date,
        "summary": abstract or f"作者: {', '.join(a for a in authors if a)}" + (f" | 会议/期刊: {venue}" if venue else ""),
        "url": url,
        "source": f"OpenAlex ({badge})",
        "radar_tag": reason_tag,
        "kind": "paper",
    }


def resolve_work(query_or_id: str) -> Optional[Dict[str, Any]]:
    key = query_or_id.strip()
    if not key:
        return None
    if key in _RESOLVED_WORK_CACHE:
        return _RESOLVED_WORK_CACHE[key]
    aid = paper_src.extract_arxiv_id(key)
    if aid:
        data = _oa_get("/works", {"filter": f"ids.openalex:https://arxiv.org/abs/{aid}", "per-page": 1})
        res = (data or {}).get("results") or []
        if not res:
            data = _oa_get("/works", {"search": aid, "per-page": 1})
            res = (data or {}).get("results") or []
    else:
        data = _oa_get("/works", {"search": key, "sort": "cited_by_count:desc", "per-page": 3})
        res = (data or {}).get("results") or []
    if not res:
        return None
    w = res[0]
    info = {
        "oa_id": str(w.get("id") or "").rsplit("/", 1)[-1],
        "title": str(w.get("display_name") or key),
        "cited_by_count": int(w.get("cited_by_count") or 0),
        "publication_year": w.get("publication_year"),
    }
    _RESOLVED_WORK_CACHE[key] = info
    return info


def resolve_author(name: str) -> Optional[Dict[str, Any]]:
    key = name.strip()
    if not key:
        return None
    if key in _RESOLVED_AUTHOR_CACHE:
        return _RESOLVED_AUTHOR_CACHE[key]
    data = _oa_get("/authors", {"search": key, "sort": "cited_by_count:desc", "per-page": 2})
    res = (data or {}).get("results") or []
    if not res:
        return None
    a = res[0]
    info = {
        "oa_id": str(a.get("id") or "").rsplit("/", 1)[-1],
        "name": str(a.get("display_name") or key),
        "works_count": int(a.get("works_count") or 0),
    }
    _RESOLVED_AUTHOR_CACHE[key] = info
    return info


def fetch_citing_works(oa_work_id: str, label: str, limit: int = 4) -> List[Dict[str, Any]]:
    since = (datetime.now(timezone.utc) - timedelta(days=config.PAPER_MAX_AGE_DAYS)).strftime("%Y-%m-%d")
    data = _oa_get(
        "/works",
        {
            "filter": f"cites:{oa_work_id},from_publication_date:{since}",
            "sort": "publication_date:desc",
            "per-page": limit,
        },
    )
    results = (data or {}).get("results") or []
    return [_work_to_item(w, f"引用了 {label[:24]}", f"引用基线《{label[:28]}》") for w in results if w.get("display_name")]


def fetch_author_recent_works(oa_author_id: str, author_name: str, limit: int = 4) -> List[Dict[str, Any]]:
    since = (datetime.now(timezone.utc) - timedelta(days=365)).strftime("%Y-%m-%d")
    data = _oa_get(
        "/works",
        {
            "filter": f"authorships.author.id:{oa_author_id},from_publication_date:{since}",
            "sort": "publication_date:desc",
            "per-page": limit,
        },
    )
    results = (data or {}).get("results") or []
    return [_work_to_item(w, f"作者:{author_name}", f"关注作者 {author_name} 新作") for w in results if w.get("display_name")]


def fetch_scholar_radar(watched_papers: List[str], watched_authors: List[str]) -> List[Dict[str, Any]]:
    """Fetch newest citing papers for watched baselines + newest papers from watched authors."""
    items: List[Dict[str, Any]] = []
    seen_fp = set()

    for pq in watched_papers[:8]:
        w = resolve_work(pq)
        if not w or not w.get("oa_id"):
            continue
        time.sleep(0.35)
        for it in fetch_citing_works(w["oa_id"], w["title"], limit=3):
            if it["fp"] not in seen_fp:
                seen_fp.add(it["fp"])
                items.append(it)

    for aname in watched_authors[:8]:
        a = resolve_author(aname)
        if not a or not a.get("oa_id"):
            continue
        time.sleep(0.35)
        for it in fetch_author_recent_works(a["oa_id"], a["name"], limit=3):
            if it["fp"] not in seen_fp:
                seen_fp.add(it["fp"])
                items.append(it)

    items.sort(key=lambda x: x.get("published_at") or "", reverse=True)
    return items


def format_scholar_snapshot(items: List[Dict[str, Any]]) -> str:
    if not items:
        return "引用雷达 & 关注作者暂未拉取到最新条目（请确认 `profile.json` 中已配置 `watches.papers` / `watches.authors`）。"
    lines = ["### 📡 引用雷达 & 关注作者最新动态"]
    for i, it in enumerate(items[:10], 1):
        pub = (it.get("published_at") or "日期未知")[:10]
        lines.append(
            f"{i}. **[{it.get('radar_tag')}]** [{it['title']}]({it['url']})（发表：`{pub}`）"
        )
    return "\n".join(lines)


# --- BibTeX Generator (arXiv official + OpenAlex fallback) ---
def fetch_bibtex(arxiv_id_or_query: str) -> str:
    """Return a clean copy-pasteable BibTeX block (zero LLM cost)."""
    aid = paper_src.extract_arxiv_id(arxiv_id_or_query)
    if aid:
        try:
            r = overseas_session.get(f"https://arxiv.org/bibtex/{aid}", timeout=config.HTTP_TIMEOUT)
            if r.status_code == 200 and "@" in r.text:
                return r.text.strip()
        except Exception as e:
            EVENTS.warn("scholar", f"arXiv bibtex err: {type(e).__name__}")
        # Fallback: construct from arXiv metadata
        meta = paper_src.fetch_arxiv_metadata(aid)
        if meta:
            year = (meta.get("published_at") or "2026")[:4]
            first_auth = re.sub(r"[^a-z0-9]", "", (meta.get("authors") or "arxiv").split(",")[0].split()[-1].lower())
            key = f"{first_auth}{year}_{aid.replace('.', '_')}"
            return (
                f"@article{{{key},\n"
                f"  title={{{meta['title']}}},\n"
                f"  author={{{meta.get('authors', '')}}},\n"
                f"  journal={{arXiv preprint arXiv:{aid}}},\n"
                f"  year={{{year}}},\n"
                f"  url={{https://arxiv.org/abs/{aid}}}\n"
                f"}}"
            )

    # Non-arXiv query: resolve via OpenAlex
    data = _oa_get("/works", {"search": arxiv_id_or_query.strip(), "per-page": 1})
    res = (data or {}).get("results") or []
    if not res:
        return ""
    w = res[0]
    title = w.get("display_name") or arxiv_id_or_query
    year = w.get("publication_year") or "2026"
    authors = " and ".join(
        ((a.get("author") or {}).get("display_name") or "")
        for a in (w.get("authorships") or [])[:8]
    )
    venue = (((w.get("primary_location") or {}).get("source") or {}).get("display_name") or "Preprint")
    doi = w.get("doi") or ""
    first_auth = re.sub(r"[^a-z0-9]", "", (authors.split(" and ")[0].split()[-1] if authors else "paper").lower())
    key = f"{first_auth}{year}"
    entry_type = "inproceedings" if any(k in venue.lower() for k in ("conference", "proceedings", "cvpr", "iccv", "neurips", "iclr", "icml", "icra", "iros", "corl", "rss")) else "article"
    venue_field = "booktitle" if entry_type == "inproceedings" else "journal"
    doi_line = f"  doi={{{doi.replace('https://doi.org/', '')}}},\n" if doi else ""
    return (
        f"@{entry_type}{{{key},\n"
        f"  title={{{title}}},\n"
        f"  author={{{authors}}},\n"
        f"  {venue_field}={{{venue}}},\n"
        f"  year={{{year}}},\n"
        f"{doi_line}"
        f"}}"
    )
