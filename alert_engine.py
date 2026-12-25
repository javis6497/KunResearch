# -*- coding: utf-8 -*-
"""Track A alert engine: P0 (resets, bypasses caps) + P1 (two-stage funnel, batch merge, cooldown, daily cap, quiet hours)."""
from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

import config
from llm_service import LLMService, QuotaExceededError
from proxy_net import EVENTS
from sources import conferences, github_hot, news, papers, resets, scholar, watch
from state_store import StateStore


def is_in_quiet_hours(now: Optional[datetime] = None) -> bool:
    dt = (now or datetime.now(config.TZ_CN)).astimezone(config.TZ_CN)
    start_s, end_s = config.QUIET_HOURS
    sh, sm = map(int, start_s.split(":"))
    eh, em = map(int, end_s.split(":"))
    cur = dt.hour * 60 + dt.minute
    st = sh * 60 + sm
    en = eh * 60 + em
    if st <= en:
        return st <= cur < en
    return cur >= st or cur < en


class AlertEngine:
    def __init__(
        self,
        state: StateStore,
        llm: LLMService,
        sender: Callable[[str], bool],
        memory_cache: Optional[Dict[str, Any]] = None,
    ):
        self.state = state
        self.llm = llm
        self.sender = sender
        self.memory_cache = memory_cache if memory_cache is not None else {}
        self._lock = threading.Lock()
        self._deferred_p1: List[Dict[str, Any]] = []  # In-memory only (quiet hours)

    # --- P0: Quota Reset Monitor (bypasses P1 daily cap & cooldown) ---
    def check_resets(self, payload: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        """Poll reset sources. First run ONLY establishes baseline without spamming."""
        if self.state.get_toggle("reset_paused", False):
            return []
        data = payload if payload is not None else resets.fetch_all_reset_candidates()
        items = data.get("items") or []
        if not items:
            return []

        if not self.state.is_baseline_initialized("resets_initialized"):
            bulk = [(it["fp"], "reset", it.get("title", ""), False) for it in items]
            self.state.mark_seen_bulk(bulk)
            self.state.set_baseline_initialized("resets_initialized", True)
            EVENTS.info("resets", f"基线已建立 ({len(items)} 条, backend={data.get('backend')})，本次不刷屏")
            return []

        triggered: List[Dict[str, Any]] = []
        for it in items:
            fp = it["fp"]
            if self.state.is_seen(fp):
                continue

            raw_type = it.get("raw_type", "")
            # Local pre-filter: ONLY spend LLM tokens on scheduled/watch entries or items with explicit upcoming-reset hints
            if raw_type not in ("scheduled", "watch") and not it.get("is_upcoming_hint"):
                blob = f"{it.get('title', '')} {it.get('summary', '')}"
                if not resets._UPCOMING_HINT_RE.search(blob):
                    self.state.mark_seen(fp, "reset", it.get("title", ""), alerted=False)
                    continue

            verdict: Dict[str, Any]
            is_sched_or_watch = raw_type in ("scheduled", "watch")
            try:
                verdict = self.llm.judge_reset_event(it)
            except QuotaExceededError as qe:
                EVENTS.warn("resets", str(qe))
                # Safe fallback: trust ONLY scheduled_reset / active_watch directly (never completed resets!)
                verdict = {
                    "is_upcoming_reset": is_sched_or_watch,
                    "product": it.get("product", "AI"),
                    "source_type": "官方计划/预告(未调LLM)" if raw_type == "scheduled" else ("AI预警预测(未调LLM)" if raw_type == "watch" else "社区线索(未调LLM)"),
                    "eta": str(it.get("eta") or ""),
                    "summary": it.get("title", "")[:120],
                    "confidence": 0.95 if raw_type == "scheduled" else (0.75 if raw_type == "watch" else 0.0),
                }
            except Exception as e:
                EVENTS.warn("resets", f"LLM judge err: {type(e).__name__}")
                verdict = {
                    "is_upcoming_reset": is_sched_or_watch,
                    "product": it.get("product", "AI"),
                    "source_type": "官方计划/预告(LLM异常)" if raw_type == "scheduled" else ("AI预警预测(LLM异常)" if raw_type == "watch" else "社区线索"),
                    "eta": str(it.get("eta") or ""),
                    "summary": it.get("title", "")[:120],
                    "confidence": 0.9 if raw_type == "scheduled" else 0.0,
                }

            is_upcoming = bool(verdict.get("is_upcoming_reset", verdict.get("is_real_reset", False)))
            if not is_upcoming:
                self.state.mark_seen(fp, "reset", it.get("title", ""), alerted=False)
                continue

            if self.state.get_toggle("quiet_hours_enabled", False) and is_in_quiet_hours() and not config.QUIET_HOURS_ALLOW_P0:
                EVENTS.info("resets", f"免打扰暂缓 P0 预告: {verdict['product']}")
                continue

            now_str = datetime.now(config.TZ_CN).strftime("%Y-%m-%d %H:%M:%S")
            eta_val = verdict.get("eta") or it.get("eta") or ""
            eta_line = f"- **预计时间**：{eta_val}\n" if eta_val else ""
            msg = (
                f"## ⏳ 【P0 额度重置预告】{verdict['product']}\n"
                f"- **摘要**：{verdict['summary']}\n"
                f"{eta_line}"
                f"- **信源性质**：{verdict['source_type']}（`{it.get('source_name')}`）\n"
                f"- **发现时间**：{now_str} (UTC+8)\n"
                f"- **原文链接**：[{it.get('url')}]({it.get('url')})"
            )
            ok = self.sender(msg)
            EVENTS.info("resets", f"P0 preview sent={ok} product={verdict['product']}")
            if ok:
                # CRITICAL: only mark seen/alerted AFTER delivery succeeds so failed pushes auto-retry!
                self.state.mark_seen(fp, "reset", it.get("title", ""), alerted=True)
                triggered.append({"item": it, "verdict": verdict, "sent": True})
            else:
                EVENTS.error("resets", f"P0 preview delivery failed for {fp}; will retry next poll")
        return triggered

    # --- P1 Dispatch with batching, cooldown, daily cap, quiet hours ---
    def emit_p1_batch(self, alerts: List[Dict[str, Any]], now_ts: Optional[float] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Apply quiet hours, cooldown, daily cap, and merge multiple P1 hits into 1 message."""
        if not alerts:
            return {"sent": False, "reason": "empty", "count": 0}
        ts = now_ts if now_ts is not None else time.time()
        dt = now or datetime.now(config.TZ_CN)

        with self._lock:
            if self.state.get_toggle("alerts_paused", False):
                return {"sent": False, "reason": "paused", "count": 0}

            if self.state.get_toggle("quiet_hours_enabled", False) and is_in_quiet_hours(dt):
                self._deferred_p1.extend(alerts)
                self._deferred_p1 = self._deferred_p1[-20:]
                return {"sent": False, "reason": "quiet_hours_deferred", "count": len(alerts)}

            counters = self.state.get_counters(dt)
            used = int(counters.get("p1_alerts", 0))
            last_ts = float(counters.get("last_p1_ts", 0.0))

            if used >= config.MAX_DAILY_P1_ALERTS:
                return {"sent": False, "reason": "daily_cap", "count": 0}

            if last_ts > 0 and (ts - last_ts) < config.P1_MIN_INTERVAL_SECONDS:
                self._deferred_p1.extend(alerts)
                self._deferred_p1 = self._deferred_p1[-20:]
                return {"sent": False, "reason": "cooldown_deferred", "count": len(alerts)}

            remaining = max(0, config.MAX_DAILY_P1_ALERTS - used)
            to_send = alerts[:remaining]
            if not to_send:
                return {"sent": False, "reason": "daily_cap", "count": 0}

            body = self._format_p1_card(to_send)
            ok = self.sender(body)
            if ok:
                self.state.record_p1_push(count=len(to_send), now_ts=ts, now=dt)
                for a in to_send:
                    self.state.mark_seen(a["fp"], a["kind"], a["title"], alerted=True, now_ts=ts)
                    self.state.add_weekly_highlight(a["kind"], a["title"], a["url"], score=a.get("score", 8.5), now_ts=ts)
                # Cache in memory so user can follow up immediately
                self.memory_cache.setdefault("recent_alerts", [])
                self.memory_cache["recent_alerts"] = (to_send + self.memory_cache["recent_alerts"])[:15]
                EVENTS.info("alerts", f"P1 batch sent={len(to_send)} (today={used + len(to_send)}/{config.MAX_DAILY_P1_ALERTS})")
                return {"sent": True, "reason": "ok", "count": len(to_send)}
            return {"sent": False, "reason": "send_failed", "count": 0}

    def flush_deferred_p1(self, now_ts: Optional[float] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
        with self._lock:
            if not self._deferred_p1:
                return {"sent": False, "reason": "none", "count": 0}
            pending = list(self._deferred_p1)
            self._deferred_p1.clear()
        res = self.emit_p1_batch(pending, now_ts=now_ts, now=now)
        if res.get("reason") in ("quiet_hours_deferred", "cooldown_deferred"):
            return res
        return res

    def _format_p1_card(self, alerts: List[Dict[str, Any]]) -> str:
        header = (
            f"## ⚡ 【P1 即时速报】共 {len(alerts)} 条高价值动态"
            if len(alerts) > 1
            else f"## ⚡ 【P1 即时速报】{alerts[0]['badge']}"
        )
        blocks = [header]
        for idx, a in enumerate(alerts, 1):
            prefix = f"### {idx}. {a['badge']} {a['title']}" if len(alerts) > 1 else f"### {a['title']}"
            lines = [
                prefix,
                f"- **评分**：`{a['score']:.1f}/10` | **为何立刻看**：{a['reason']}",
            ]
            if a.get("pub_date"):
                lines.append(f"- **发布/发表时间**：`{a['pub_date']}`")
            if a.get("summary"):
                lines.append(f"- **要点**：{a['summary']}")
            if a.get("hint"):
                lines.append(f"- *{a['hint']}*")
            lines.append(f"- **链接**：[原文/仓库]({a['url']})")
            blocks.append("\n".join(lines))
        return "\n\n".join(blocks)

    # --- Track A1/A2/A3/A4 scanners ---
    def check_ai_news_alerts(self, candidates: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        if self.state.get_toggle("alerts_paused", False):
            return {"sent": False, "reason": "paused", "count": 0}
        raw = candidates if candidates is not None else news.fetch_ai_news_candidates()
        # Hard 24-hour filter for AI news alerts
        raw = [it for it in raw if news.is_within_hours(it, config.NEWS_MAX_AGE_HOURS)]
        fresh = [it for it in raw if not self.state.is_seen(it["fp"])]
        if not fresh:
            return {"sent": False, "reason": "no_new", "count": 0}
        shortlisted = news.filter_news_candidates(
            fresh, min_local_score=4.5, preferences=self.state.get_preferences()
        )
        dropped = [it for it in fresh if it["fp"] not in {s["fp"] for s in shortlisted}]
        if dropped:
            self.state.mark_seen_bulk([(d["fp"], "news", d["title"], False) for d in dropped])

        hits: List[Dict[str, Any]] = []
        for it in shortlisted[:6]:
            try:
                res = self.llm.score_news_item(it)
            except QuotaExceededError as qe:
                EVENTS.warn("alerts", str(qe))
                break
            except Exception as e:
                EVENTS.warn("alerts", f"news score err: {type(e).__name__}")
                continue
            sc = float(res.get("score", 0.0))
            if sc >= config.NEWS_ALERT_THRESHOLD:
                summary = "；".join(res.get("bullets") or []) or it.get("summary", "")[:140]
                hits.append({
                    "fp": it["fp"],
                    "kind": "news",
                    "badge": "AI 重大动态",
                    "title": it["title"],
                    "score": sc,
                    "reason": res.get("why_now") or "高价值 AI 动态",
                    "summary": summary,
                    "pub_date": news.format_news_time_bjt(it) + " (UTC+8)",
                    "url": it["url"],
                })
            else:
                self.state.mark_seen(it["fp"], "news", it["title"], alerted=False)
        return self.emit_p1_batch(hits)

    def check_github_alerts(self, candidates: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        if self.state.get_toggle("alerts_paused", False):
            return {"sent": False, "reason": "paused", "count": 0}
        raw = candidates if candidates is not None else github_hot.fetch_github_hot_candidates(self.state)
        fresh = [r for r in raw if not self.state.is_seen(r["fp"])]
        if not fresh:
            return {"sent": False, "reason": "no_new", "count": 0}

        hits: List[Dict[str, Any]] = []
        for repo in fresh[:5]:
            try:
                res = self.llm.score_github_repo(repo)
            except QuotaExceededError as qe:
                EVENTS.warn("alerts", str(qe))
                break
            except Exception as e:
                EVENTS.warn("alerts", f"gh score err: {type(e).__name__}")
                continue
            sc = float(res.get("score", 0.0))
            if res.get("is_real_project") and sc >= config.GITHUB_ALERT_THRESHOLD:
                hits.append({
                    "fp": repo["fp"],
                    "kind": "github",
                    "badge": f"GitHub {repo.get('trigger_reason','热点')}",
                    "title": f"{repo['full_name']} (⭐{repo['stars']})",
                    "score": sc,
                    "reason": res.get("why_relevant") or repo.get("trigger_reason", "高热项目"),
                    "summary": res.get("summary") or repo.get("description", "")[:140],
                    "url": repo["url"],
                })
            else:
                self.state.mark_seen(repo["fp"], "github", repo["full_name"], alerted=False)
        return self.emit_p1_batch(hits)

    def check_paper_alerts(self, candidates: Optional[List[Dict[str, Any]]] = None, source_tag: str = "papers") -> Dict[str, Any]:
        if self.state.get_toggle("alerts_paused", False):
            return {"sent": False, "reason": "paused", "count": 0}
        if candidates is None:
            raw = papers.fetch_arxiv_papers(max_per_query=6) if source_tag == "arxiv" else news.fetch_hf_daily_papers(limit=15)
        else:
            raw = candidates
        # Immediate P1 paper alerts strictly target recent papers (<= 365 days)
        raw = [p for p in raw if papers.is_paper_within_days(p, max_days=365)]
        fresh = [p for p in raw if not self.state.is_seen(p["fp"])]
        if not fresh:
            return {"sent": False, "reason": "no_new", "count": 0}

        prefs = self.state.get_preferences()
        scored_local = []
        dropped = []
        for p in fresh:
            lsc, lreasons = papers.local_paper_score(p, preferences=prefs)
            if lsc >= 4.0:
                cp = dict(p)
                cp["local_score"] = lsc
                cp["local_reasons"] = lreasons
                scored_local.append(cp)
            else:
                dropped.append(p)
        if dropped:
            self.state.mark_seen_bulk([(d["fp"], "paper", d["title"], False) for d in dropped])
        scored_local.sort(key=lambda x: x["local_score"], reverse=True)

        hits: List[Dict[str, Any]] = []
        for p in scored_local[:4]:
            try:
                res = self.llm.score_paper_item(p)
            except QuotaExceededError as qe:
                EVENTS.warn("alerts", str(qe))
                break
            except Exception as e:
                EVENTS.warn("alerts", f"paper score err: {type(e).__name__}")
                continue
            sc = float(res.get("score", 0.0))
            if sc >= config.PAPER_ALERT_THRESHOLD:
                hits.append({
                    "fp": p["fp"],
                    "kind": "paper",
                    "badge": "S 级高契合论文",
                    "title": p["title"],
                    "score": sc,
                    "reason": res.get("match_reason") or "高度契合当前课题",
                    "summary": res.get("core_contribution") or p.get("summary", "")[:160],
                    "pub_date": papers.format_paper_date(p),
                    "hint": "可回复「深度精读」或直接发链接触发 PRO_MODEL 全文拆解（纯内存，不落盘）。",
                    "url": p["url"],
                    "arxiv_id": p.get("arxiv_id", ""),
                })
            else:
                self.state.mark_seen(p["fp"], "paper", p["title"], alerted=False)
        return self.emit_p1_batch(hits)

    # --- v4 Track A Scanners: Scholar Radar, Repo/Code Watches, Conference DDLs ---
    def check_scholar_alerts(self, items: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        if self.state.get_toggle("alerts_paused", False):
            return {"sent": False, "reason": "paused", "count": 0}
        watches = self.state.get_watches()
        wp = list(dict.fromkeys(list(config.WATCHED_PAPERS) + list(watches["papers"])))
        wa = list(dict.fromkeys(list(config.WATCHED_AUTHORS) + list(watches["authors"])))
        if not wp and not wa:
            return {"sent": False, "reason": "no_watch_targets", "count": 0}

        raw = items if items is not None else scholar.fetch_scholar_radar(wp, wa)
        if not raw:
            return {"sent": False, "reason": "empty", "count": 0}

        if not self.state.is_baseline_initialized("scholar_initialized"):
            self.state.mark_seen_bulk([(it["fp"], "paper", it["title"], False) for it in raw])
            self.state.set_baseline_initialized("scholar_initialized", True)
            EVENTS.info("scholar", f"引用/作者雷达基线已建立 ({len(raw)} 条)")
            return {"sent": False, "reason": "baseline", "count": 0}

        fresh = [it for it in raw if not self.state.is_seen(it["fp"])]
        if not fresh:
            return {"sent": False, "reason": "no_new", "count": 0}

        hits: List[Dict[str, Any]] = []
        for it in fresh[:5]:
            hits.append({
                "fp": it["fp"],
                "kind": "paper",
                "badge": f"引用/作者雷达",
                "title": it["title"],
                "score": 9.2,
                "reason": it.get("radar_tag") or "命中关注基线/作者",
                "summary": it.get("summary", "")[:180],
                "pub_date": (it.get("published_at") or "日期未知")[:10],
                "hint": "可发 arXiv 链接触发全文精读，或回复「给 BibTeX」。",
                "url": it["url"],
            })
        return self.emit_p1_batch(hits)

    def check_repo_and_code_watches(self) -> Dict[str, Any]:
        if self.state.get_toggle("alerts_paused", False):
            return {"sent": False, "reason": "paused", "count": 0}
        hits = watch.check_watched_repos(self.state) + watch.check_paper_code_watches(self.state)
        fresh = [h for h in hits if not self.state.is_seen(h["fp"])]
        if not fresh:
            return {"sent": False, "reason": "no_new", "count": 0}
        return self.emit_p1_batch(fresh)

    def check_conference_ddls(self) -> int:
        if self.state.get_toggle("schedule_paused", False):
            return 0
        due = conferences.get_due_ddl_reminders(self.state)
        if not due:
            return 0
        lines = ["## 📅 【顶会截稿提醒】"]
        for d in due:
            link_txt = f" | [官网]({d['link']})" if d.get("link") else ""
            lines.append(
                f"- **{d['name']}** 仅剩 **`{d['days_left']:.1f}` 天**（触发 `{d['threshold']}天` 预警）\n"
                f"  - 北京时间截稿：`{d['deadline_bjt']}`{link_txt}"
            )
        ok = self.sender("\n".join(lines))
        EVENTS.info("ddl", f"DDL reminder sent={ok} count={len(due)}")
        return len(due) if ok else 0
