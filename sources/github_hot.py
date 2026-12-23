# -*- coding: utf-8 -*-
"""GitHub Search API client (strict short-query compliance, rate-limit backoff, velocity snapshots, README fetch)."""
from __future__ import annotations

import base64
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import config
from proxy_net import EVENTS, overseas_session
from secret_store import get_secret
from state_store import StateStore, make_fingerprint

GH_API_BASE = "https://api.github.com"
_GH_LOCK = threading.Lock()
_LAST_GH_CALL_TS = 0.0

_BOOL_OP_RE = re.compile(r"\b(?:AND|OR|NOT)\b")
_REPO_URL_RE = re.compile(r"github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", re.I)


def validate_github_query(query: str) -> Tuple[bool, str]:
    """Enforce GitHub REST Search API rule: <= 5 AND/OR/NOT operators and <= 256 chars."""
    q = (query or "").strip()
    if not q:
        return False, "Query is empty"
    if len(q) > 256:
        return False, f"Query too long ({len(q)} > 256 chars)"
    ops = _BOOL_OP_RE.findall(q)
    if len(ops) > 5:
        return False, f"Too many logical operators ({len(ops)} > 5)"
    return True, "OK"


def extract_repo_full_name(text: str) -> Optional[str]:
    m = _REPO_URL_RE.search(text or "")
    if not m:
        return None
    full = m.group(1).rstrip("/").removesuffix(".git")
    parts = full.split("/")
    if len(parts) == 2 and all(parts):
        return full
    return None


def _gh_headers() -> Dict[str, str]:
    hdrs = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": config.USER_AGENT,
    }
    tok = get_secret("GITHUB_TOKEN")
    if tok:
        hdrs["Authorization"] = f"Bearer {tok}"
    return hdrs


def _gh_throttled_get(url: str, params: Optional[Dict[str, Any]] = None) -> Any:
    """Serialized GitHub API call with >= 3.2s gap and 403/429 backoff."""
    global _LAST_GH_CALL_TS
    with _GH_LOCK:
        now = time.monotonic()
        wait = config.GITHUB_MIN_REQUEST_GAP - (now - _LAST_GH_CALL_TS)
        if wait > 0:
            time.sleep(wait)
        for attempt in range(2):
            r = overseas_session.get(url, params=params, headers=_gh_headers(), timeout=config.HTTP_TIMEOUT)
            _LAST_GH_CALL_TS = time.monotonic()
            if r.status_code in (403, 429):
                rem = r.headers.get("X-RateLimit-Remaining")
                if r.status_code == 429 or rem == "0":
                    retry_after = r.headers.get("Retry-After")
                    sleep_s = 15
                    if retry_after and retry_after.isdigit():
                        sleep_s = min(60, int(retry_after))
                    EVENTS.warn("github", f"Rate limit HTTP {r.status_code}, sleeping {sleep_s}s")
                    if attempt == 0:
                        time.sleep(sleep_s)
                        continue
            return r
        return r


def _format_repo(item: Dict[str, Any]) -> Dict[str, Any]:
    rid = str(item.get("id") or item.get("full_name"))
    full = item.get("full_name") or ""
    return {
        "repo_id": rid,
        "fp": make_fingerprint(f"gh:{rid}"),
        "full_name": full,
        "url": item.get("html_url") or f"https://github.com/{full}",
        "description": (item.get("description") or "").strip(),
        "stars": int(item.get("stargazers_count") or 0),
        "forks": int(item.get("forks_count") or 0),
        "language": item.get("language") or "N/A",
        "topics": item.get("topics") or [],
        "created_at": item.get("created_at") or "",
        "pushed_at": item.get("pushed_at") or "",
        "kind": "github",
    }


def search_github_raw(query: str, sort: str = "stars", per_page: int = 10) -> List[Dict[str, Any]]:
    ok, reason = validate_github_query(query)
    if not ok:
        raise ValueError(f"Non-compliant GitHub query: {reason} | q={query!r}")
    r = _gh_throttled_get(
        f"{GH_API_BASE}/search/repositories",
        params={"q": query, "sort": sort, "order": "desc", "per_page": min(per_page, 30)},
    )
    if r.status_code != 200:
        raise RuntimeError(f"GitHub Search HTTP {r.status_code}: {r.text[:160]}")
    items = r.json().get("items", [])
    return [_format_repo(it) for it in items]


def search_github(
    query: str,
    sort: str = "stars",
    days: Optional[int] = None,
    max_results: int = 8,
) -> List[Dict[str, Any]]:
    """On-demand user-requested GitHub search, auto-sanitizing to comply with <=5 ops / <=256 chars."""
    q = " ".join((query or "").strip().split())
    if days and days > 0 and "created:" not in q and "pushed:" not in q:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
        q = f"{q} pushed:>={since}"
    ok, _ = validate_github_query(q)
    if not ok:
        # Trim extra boolean operators safely if LLM accidentally emitted >5
        q = re.sub(r"\b(?:AND|OR|NOT)\b", " ", q)[:240].strip()
    return search_github_raw(q, sort=sort, per_page=max_results)


def _is_topic_relevant(repo: Dict[str, Any]) -> bool:
    blob = f"{repo.get('full_name','')} {repo.get('description','')} {' '.join(repo.get('topics',[]))}".lower()
    return any(k in blob for k in config.GITHUB_TOPIC_KEYWORDS)


def _age_hours(iso_str: str) -> float:
    if not iso_str:
        return 9999.0
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        return max(0.1, (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0)
    except Exception:
        return 9999.0


def fetch_github_hot_candidates(state: StateStore) -> List[Dict[str, Any]]:
    """Fetch newly created surging repos + topic-relevant repos, computing star velocity vs snapshots."""
    since_new = (datetime.now(timezone.utc) - timedelta(days=4)).strftime("%Y-%m-%d")
    candidates: List[Dict[str, Any]] = []
    seen_id = set()

    for base_q in config.GITHUB_HOT_QUERIES_NEW:
        q = f"({base_q}) created:>={since_new}"
        try:
            for repo in search_github_raw(q, sort="stars", per_page=8):
                if repo["repo_id"] in seen_id:
                    continue
                seen_id.add(repo["repo_id"])
                candidates.append(repo)
        except Exception as e:
            EVENTS.warn("github", f"Hot query err ({base_q}): {type(e).__name__}")

    # Annotate velocity against state.repo_snapshots
    now_ts = time.time()
    qualified: List[Dict[str, Any]] = []
    for repo in candidates:
        prev = state.update_repo_snapshot(repo["repo_id"], repo["stars"], now_ts=now_ts)
        age_h = _age_hours(repo["created_at"])
        delta_stars = 0
        rate_per_hr = 0.0
        if prev:
            prev_stars, prev_ts = prev
            dt_h = max(0.25, (now_ts - prev_ts) / 3600.0)
            delta_stars = max(0, repo["stars"] - prev_stars)
            rate_per_hr = round(delta_stars / dt_h, 2)
        repo["age_hours"] = round(age_h, 1)
        repo["delta_stars"] = delta_stars
        repo["rate_per_hr"] = rate_per_hr
        repo["is_topic_match"] = _is_topic_relevant(repo)

        is_viral = (age_h <= config.GITHUB_VIRAL_HOURS and repo["stars"] >= config.GITHUB_VIRAL_STARS) or (
            delta_stars >= config.GITHUB_SPIKE_DELTA and rate_per_hr >= config.GITHUB_SPIKE_RATE_PER_HR
        )
        is_topic_hot = repo["is_topic_match"] and repo["stars"] >= config.GITHUB_TOPIC_MIN_STARS
        if is_viral or is_topic_hot:
            repo["trigger_reason"] = "爆发飙升" if is_viral else "课题高契合"
            qualified.append(repo)

    qualified.sort(key=lambda r: (r["is_topic_match"], r["stars"], r["delta_stars"]), reverse=True)
    return qualified


def fetch_github_3day_report_data() -> Dict[str, List[Dict[str, Any]]]:
    """Track B 3-day report: new rising repos (last 3-5 days) + active older relevant repos (pushed <=14d)."""
    since_new = (datetime.now(timezone.utc) - timedelta(days=5)).strftime("%Y-%m-%d")
    since_active = (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%d")
    created_before = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")

    new_repos: List[Dict[str, Any]] = []
    seen = set()
    for base_q in config.GITHUB_HOT_QUERIES_NEW:
        q = f"({base_q}) created:>={since_new}"
        try:
            for r in search_github_raw(q, sort="stars", per_page=6):
                if r["repo_id"] not in seen:
                    seen.add(r["repo_id"])
                    new_repos.append(r)
        except Exception as e:
            EVENTS.warn("github", f"3d new err: {type(e).__name__}")

    active_old: List[Dict[str, Any]] = []
    seen_old = set()
    for base_q in config.GITHUB_HOT_QUERIES_ACTIVE_OLD:
        q = f"({base_q}) pushed:>={since_active} created:<{created_before}"
        try:
            for r in search_github_raw(q, sort="stars", per_page=6):
                if r["repo_id"] not in seen_old:
                    seen_old.add(r["repo_id"])
                    active_old.append(r)
        except Exception as e:
            EVENTS.warn("github", f"3d active old err: {type(e).__name__}")

    new_repos.sort(key=lambda x: x["stars"], reverse=True)
    active_old.sort(key=lambda x: x["stars"], reverse=True)
    return {"new_repos": new_repos[:10], "active_old": active_old[:8]}


def fetch_repo_readme(full_name: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Fetch GitHub repo metadata and README strictly in memory."""
    meta = None
    readme = ""
    try:
        r = _gh_throttled_get(f"{GH_API_BASE}/repos/{full_name}")
        if r.status_code == 200:
            meta = _format_repo(r.json())
    except Exception as e:
        EVENTS.warn("github", f"Repo meta err ({full_name}): {type(e).__name__}")

    try:
        r2 = _gh_throttled_get(f"{GH_API_BASE}/repos/{full_name}/readme")
        if r2.status_code == 200:
            data = r2.json()
            if data.get("encoding") == "base64" and data.get("content"):
                readme = base64.b64decode(data["content"]).decode("utf-8", errors="replace")
                readme = readme[: config.README_MAX_CHARS]
    except Exception as e:
        EVENTS.warn("github", f"README err ({full_name}): {type(e).__name__}")
    return meta, readme
