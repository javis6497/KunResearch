# -*- coding: utf-8 -*-
"""GitHub Repository Release Watch + Paper Code-Release Radar."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

import config
from proxy_net import EVENTS
from sources import github_hot, papers
from state_store import StateStore, make_fingerprint

_GH_LINK_RE = re.compile(r"https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", re.I)


def fetch_latest_release_or_tag(full_name: str) -> Optional[Dict[str, str]]:
    """Query GitHub latest release, falling back to latest tag."""
    try:
        r = github_hot._gh_throttled_get(f"{github_hot.GH_API_BASE}/repos/{full_name}/releases/latest")
        if r.status_code == 200:
            d = r.json()
            tag = str(d.get("tag_name") or "").strip()
            if tag:
                return {
                    "tag": tag,
                    "name": str(d.get("name") or tag),
                    "url": str(d.get("html_url") or f"https://github.com/{full_name}/releases"),
                    "published_at": str(d.get("published_at") or ""),
                    "body": " ".join(str(d.get("body") or "").split())[:260],
                }
    except Exception as e:
        EVENTS.warn("watch", f"release check err ({full_name}): {type(e).__name__}")

    # Fallback: latest tag
    try:
        r2 = github_hot._gh_throttled_get(f"{github_hot.GH_API_BASE}/repos/{full_name}/tags", params={"per_page": 1})
        if r2.status_code == 200:
            arr = r2.json()
            if isinstance(arr, list) and arr:
                tag = str(arr[0].get("name") or "").strip()
                if tag:
                    return {
                        "tag": tag,
                        "name": tag,
                        "url": f"https://github.com/{full_name}/releases/tag/{tag}",
                        "published_at": "",
                        "body": "新 Tag 发布",
                    }
    except Exception as e:
        EVENTS.warn("watch", f"tag check err ({full_name}): {type(e).__name__}")
    return None


def check_watched_repos(state: StateStore) -> List[Dict[str, Any]]:
    """Check all profile + user-added watched repos for new releases/tags."""
    watches = state.get_watches()
    repo_names = list(dict.fromkeys(list(config.WATCHED_REPOS) + list(watches["repos"].keys())))
    if not repo_names:
        return []

    initialized = state.is_baseline_initialized("repo_watch_initialized")
    new_releases: List[Dict[str, Any]] = []

    for full_name in repo_names[:15]:
        rel = fetch_latest_release_or_tag(full_name)
        if not rel:
            continue
        prev_tag = state.upsert_repo_watch(full_name, last_tag=rel["tag"])
        if not initialized or not prev_tag:
            continue
        if rel["tag"] != prev_tag:
            new_releases.append({
                "fp": make_fingerprint(f"release:{full_name}:{rel['tag']}"),
                "kind": "github",
                "badge": "关注仓库新版本",
                "title": f"{full_name} {rel['tag']}",
                "score": 9.0,
                "reason": f"版本更新：{prev_tag} → {rel['tag']}",
                "summary": rel["body"] or rel["name"],
                "pub_date": rel["published_at"][:10] if rel["published_at"] else "",
                "url": rel["url"],
            })

    if not initialized:
        state.set_baseline_initialized("repo_watch_initialized", True)
        EVENTS.info("watch", f"Repo watch baseline initialized ({len(repo_names)} repos)")
    return new_releases


def check_paper_code_watches(state: StateStore) -> List[Dict[str, Any]]:
    """Check tracked 'coming soon' papers to see if official GitHub code has appeared."""
    watches = state.get_watches()
    code_map = watches.get("code") or {}
    if not code_map:
        return []

    found_alerts: List[Dict[str, Any]] = []
    for aid, info in list(code_map.items()):
        if info.get("found"):
            continue
        code_url = ""
        # 1. Re-check arXiv abstract for a GitHub link
        meta = papers.fetch_arxiv_metadata(aid)
        if meta:
            m = _GH_LINK_RE.search(meta.get("summary") or "")
            if m:
                code_url = f"https://github.com/{m.group(1).rstrip('.,);')}"

        # 2. Search GitHub for the exact arXiv ID
        if not code_url:
            try:
                hits = github_hot.search_github_raw(f'"{aid}"', sort="stars", per_page=3)
                if hits:
                    code_url = hits[0]["url"]
            except Exception as e:
                EVENTS.warn("watch", f"code radar gh err ({aid}): {type(e).__name__}")

        if code_url:
            state.mark_code_watch_found(aid)
            found_alerts.append({
                "fp": make_fingerprint(f"codefound:{aid}:{code_url}"),
                "kind": "github",
                "badge": "催代码雷达命中",
                "title": f"代码已放出：{info.get('title') or aid}",
                "score": 9.5,
                "reason": f"追踪论文 arXiv:{aid} 检测到开源仓库",
                "summary": f"仓库地址：{code_url}",
                "url": code_url,
            })
    return found_alerts
