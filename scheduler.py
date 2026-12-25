# -*- coding: utf-8 -*-
"""Unified scheduler: Track B scheduled reports (09:30 / 10:00 / 3-day 10:30 + catch-up) + Track A polling loops."""
from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

import config
from alert_engine import AlertEngine
from llm_service import LLMService, QuotaExceededError
from proxy_net import EVENTS
from sources import github_hot, news, papers, resets
from state_store import StateStore, today_bjt_str


def _hm_to_minutes(hm: str) -> int:
    h, m = map(int, hm.split(":"))
    return h * 60 + m


def is_github_report_due(last_date_str: str, today_str: str, interval_days: int = config.GITHUB_REPORT_INTERVAL_DAYS) -> bool:
    """Return True if never run or >= interval_days since last_github_report_date."""
    if not last_date_str:
        return True
    try:
        last_dt = datetime.strptime(last_date_str, "%Y-%m-%d").date()
        cur_dt = datetime.strptime(today_str, "%Y-%m-%d").date()
        return (cur_dt - last_dt).days >= interval_days
    except ValueError:
        return True


class KunResearchScheduler:
    def __init__(
        self,
        state: StateStore,
        llm: LLMService,
        alerts: AlertEngine,
        sender: Callable[[str, str], bool],
        memory_cache: Dict[str, Any],
        group_sender: Optional[Callable[[str, str, str], bool]] = None,
    ):
        self.state = state
        self.llm = llm
        self.alerts = alerts
        self.sender = sender
        self.group_sender = group_sender
        self.memory_cache = memory_cache
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_poll: Dict[str, float] = {
            "codex_mcp": 0.0,
            "resets": 0.0,
            "news": 0.0,
            "hf_papers": 0.0,
            "arxiv": 0.0,
            "github": 0.0,
            "scholar": 0.0,
            "watch": 0.0,
            "ddl": 0.0,
            "prune": 0.0,
        }
        self._last_poll_labels: Dict[str, str] = {k: "未执行" for k in self._last_poll}
        self._run_lock = threading.Lock()

    def get_poll_timestamps(self) -> Dict[str, str]:
        return dict(self._last_poll_labels)

    def _stamp_poll(self, key: str) -> None:
        self._last_poll[key] = time.time()
        self._last_poll_labels[key] = datetime.now(config.TZ_CN).strftime("%H:%M:%S")

    # --- Track B report builders (shared by scheduler & manual triggers) ---
    def run_ai_report(self, mark_complete: bool = False) -> str:
        items = [it for it in news.fetch_ai_news_candidates(max_per_query=12) if news.is_within_hours(it, config.NEWS_MAX_AGE_HOURS)]
        if not items:
            if mark_complete:
                md = "## AI 资讯日报\n过去 24 小时内暂未抓取到符合条件的最新 AI 资讯。"
                if self.sender(md, "AI 资讯日报"):
                    self.state.set_last_run_date("last_ai_report_date", today_bjt_str())
                return md
            return "过去 24 小时内暂未抓取到最新的 AI 资讯。"
        alerted_titles = [it["title"] for it in items if self.state.is_alerted(it["fp"])]
        fresh_items = [it for it in items if not self.state.is_alerted(it["fp"])]
        candidates = news.filter_news_candidates(
            fresh_items, min_local_score=2.5, preferences=self.state.get_preferences()
        ) or fresh_items[:15]
        for it in candidates[:5]:
            self.state.add_weekly_highlight("news", it["title"], it["url"], score=it.get("local_score", 6.0))
        try:
            md = self.llm.summarize_ai_news_report(candidates, alerted_titles)
        except QuotaExceededError:
            md = "## AI 资讯日报（近 24h，LLM 额度已满，原始链接）\n" + "\n".join(
                f"- [{it['title']}]({it['url']})（{it['source']} | {news.format_news_time_bjt(it)}）" for it in candidates[:12]
            )
        if mark_complete:
            ok = self.sender(md, "AI 资讯日报")
            if not ok:
                raise RuntimeError("钉钉推送失败")
            self.state.set_last_run_date("last_ai_report_date", today_bjt_str())
        self.memory_cache["last_news"] = candidates[:12]
        return md

    def run_paper_report(self, mark_complete: bool = False) -> str:
        arxiv_list = papers.fetch_arxiv_papers(max_per_query=10, max_age_days=config.PAPER_MAX_AGE_DAYS)
        hf_list = [p for p in news.fetch_hf_daily_papers(limit=12) if papers.is_paper_within_days(p, config.PAPER_MAX_AGE_DAYS)]
        combined = []
        seen_fp = set()
        for p in arxiv_list + hf_list:
            if p["fp"] not in seen_fp:
                seen_fp.add(p["fp"])
                combined.append(p)
        if not combined:
            raise RuntimeError("未获取到近 2 年的 arXiv/HF 论文数据")

        alerted_titles = [p["title"] for p in combined if self.state.is_alerted(p["fp"])]
        non_alerted = [p for p in combined if not self.state.is_alerted(p["fp"])]
        prefs = self.state.get_preferences()
        for p in non_alerted:
            p["_lscore"], p["_lreasons"] = papers.local_paper_score(p, preferences=prefs)
            p["_in2y"] = 1 if papers.is_paper_within_days(p, config.PAPER_MAX_AGE_DAYS) else 0
            p["_pubdate"] = papers.format_paper_date(p)
        non_alerted.sort(key=lambda x: (x["_in2y"], x["_lscore"], x.get("published_at") or "", x.get("upvotes", 0)), reverse=True)
        selected = non_alerted[: config.PAPER_DAILY_TARGET]
        self.memory_cache["last_papers"] = selected
        for p in selected[:4]:
            self.state.add_weekly_highlight("paper", f"[{p['_pubdate']}] {p['title']}", p["url"], score=p["_lscore"])

        try:
            md = self.llm.summarize_paper_report(selected, alerted_titles)
        except QuotaExceededError:
            md = "## 科研论文日报（优先近 2 年新发表，LLM 额度已满）\n" + "\n".join(
                f"{i+1}. [{p['title']}]({p['url']})（发表：`{p['_pubdate']}` | {p['source']}）" for i, p in enumerate(selected)
            )
        if mark_complete:
            ok = self.sender(md, "科研论文日报")
            if not ok:
                raise RuntimeError("钉钉推送失败")
            self.state.set_last_run_date("last_paper_report_date", today_bjt_str())
        return md

    def run_github_report(self, mark_complete: bool = False) -> str:
        data = github_hot.fetch_github_3day_report_data()
        new_repos = [r for r in data["new_repos"] if not self.state.is_alerted(r["fp"])]
        active_old = data["active_old"]
        if not new_repos and not active_old:
            raise RuntimeError("未获取到 GitHub 热点仓库")
        try:
            md = self.llm.summarize_github_report(new_repos, active_old)
        except QuotaExceededError:
            md = "## GitHub 热点汇总（LLM 额度已满，原始列表）\n" + "\n".join(
                f"- [{r['full_name']}]({r['url']}) ⭐{r['stars']}" for r in (new_repos + active_old)[:12]
            )
        if mark_complete:
            ok = self.sender(md, "GitHub 热点专项汇报")
            if not ok:
                raise RuntimeError("钉钉推送失败")
            self.state.set_last_run_date("last_github_report_date", today_bjt_str())
        self.memory_cache["last_github"] = (new_repos + active_old)[:12]
        for r in new_repos[:3]:
            self.state.add_weekly_highlight("github", f"{r['full_name']} (⭐{r['stars']})", r["url"], score=8.0)
        return md

    def run_weekly_report(self, mark_complete: bool = False) -> str:
        highlights = self.state.get_weekly_highlights(days=7)
        if not highlights:
            msg = "## KunResearch 每周趋势综述\n过去 7 天暂未积累足够的高光素材（随着每日汇报与 P1 快报运行，下周日将自动汇总）。"
            if mark_complete:
                self.state.set_last_run_date("last_weekly_report_date", today_bjt_str())
            return msg
        try:
            md = self.llm.summarize_weekly_digest(highlights)
        except QuotaExceededError:
            md = "## KunResearch 每周趋势综述（LLM 额度已满，高光链接）\n" + "\n".join(
                f"- [{h['kind']}] [{h['title']}]({h['url']})" for h in highlights[:15]
            )
        if mark_complete:
            ok = self.sender(md, "KunResearch 每周趋势综述")
            if not ok:
                raise RuntimeError("周报推送失败")
            self.state.set_last_run_date("last_weekly_report_date", today_bjt_str())
            self.state.clear_weekly_highlights()
        return md

    def _fire_due_reminders(self, now_ts: float) -> None:
        due = self.state.pop_due_reminders(now_ts=now_ts)
        for rem in due:
            now_s = datetime.now(config.TZ_CN).strftime("%Y-%m-%d %H:%M")
            body = f"## ⏰ 定时提醒\n- **事项**：{rem['text']}\n- **触发时间**：{now_s} (UTC+8)"
            gid = rem.get("group_id") or ""
            sent = False
            if gid and self.group_sender:
                sent = self.group_sender(gid, body, "KunResearch 定时提醒")
            if not sent:
                sent = self.sender(body, "KunResearch 定时提醒")
            EVENTS.info("remind", f"Fired reminder {rem.get('id')} sent={sent}")

    # --- Task execution with retry limit & single failure alert ---
    def _maybe_run_scheduled_task(
        self,
        task_key: str,
        label: str,
        state_date_field: str,
        plan_hm: str,
        runner: Callable[[bool], str],
        now_dt: datetime,
        due_override: Optional[bool] = None,
    ) -> None:
        if self.state.get_toggle("schedule_paused", False):
            return
        today = today_bjt_str(now_dt)
        last_date = self.state.get_last_run_date(state_date_field)
        is_due = due_override if due_override is not None else (last_date != today)
        if not is_due:
            return
        now_min = now_dt.hour * 60 + now_dt.minute
        if now_min < _hm_to_minutes(plan_hm):
            return
        retries = self.state.get_retry_count(task_key, today)
        if retries >= config.MAX_DAILY_TASK_RETRIES:
            return
        self.state.increment_retry(task_key, today)
        EVENTS.info("sched", f"Running {label} (attempt {retries + 1}/{config.MAX_DAILY_TASK_RETRIES})")
        try:
            runner(True)
            EVENTS.info("sched", f"{label} completed & sent")
        except Exception as e:
            EVENTS.error("sched", f"{label} failed: {type(e).__name__}: {e}")
            if not self.state.is_fail_alerted(task_key, today):
                self.state.mark_fail_alerted(task_key, today)
                self.sender(
                    f"⚠️ 定时任务「{label}」执行失败：`{type(e).__name__}: {str(e)[:180]}`\n将在稍后自动重试（未标记已完成）。",
                    "KunResearch 异常告警",
                )

    def _tick(self) -> None:
        if not self._run_lock.acquire(blocking=False):
            return
        try:
            now_dt = datetime.now(config.TZ_CN)
            now_ts = time.time()
            today = today_bjt_str(now_dt)

            # Fire any due natural-language reminders immediately (30s precision)
            self._fire_due_reminders(now_ts)

            # Flush any deferred quiet-hours / cooldown P1 alerts
            self.alerts.flush_deferred_p1(now_ts=now_ts, now=now_dt)

            # Track B scheduled reports (with catch-up if boot/network was late)
            self._maybe_run_scheduled_task(
                "ai_report", "AI 资讯日报", "last_ai_report_date",
                config.AI_REPORT_TIME, self.run_ai_report, now_dt,
            )
            self._maybe_run_scheduled_task(
                "paper_report", "科研论文日报", "last_paper_report_date",
                config.PAPER_REPORT_TIME, self.run_paper_report, now_dt,
            )
            gh_due = is_github_report_due(
                self.state.get_last_run_date("last_github_report_date"),
                today,
                config.GITHUB_REPORT_INTERVAL_DAYS,
            )
            self._maybe_run_scheduled_task(
                "github_report", "GitHub 热点专项汇报", "last_github_report_date",
                config.GITHUB_REPORT_TIME, self.run_github_report, now_dt,
                due_override=gh_due,
            )

            if config.WEEKLY_REPORT_ENABLED and now_dt.weekday() == config.WEEKLY_REPORT_WEEKDAY:
                self._maybe_run_scheduled_task(
                    "weekly_report", "每周趋势综述", "last_weekly_report_date",
                    config.WEEKLY_REPORT_TIME, self.run_weekly_report, now_dt,
                )

            # Track A async polling loops (run sequentially inside worker tick to stay ultra lightweight)
            if now_ts - self._last_poll["codex_mcp"] >= config.CODEX_MCP_POLL_INTERVAL:
                self._stamp_poll("codex_mcp")
                try:
                    self.alerts.check_resets(payload=resets.fetch_codex_only_candidates())
                except Exception as e:
                    EVENTS.error("poll", f"codex_mcp err: {type(e).__name__}")

            if now_ts - self._last_poll["resets"] >= config.RESET_POLL_INTERVAL:
                self._stamp_poll("resets")
                try:
                    self.alerts.check_resets()
                except Exception as e:
                    EVENTS.error("poll", f"resets err: {type(e).__name__}")

            if now_ts - self._last_poll["news"] >= config.NEWS_POLL_INTERVAL:
                self._stamp_poll("news")
                try:
                    self.alerts.check_ai_news_alerts()
                except Exception as e:
                    EVENTS.error("poll", f"news err: {type(e).__name__}")

            if now_ts - self._last_poll["hf_papers"] >= config.HF_PAPERS_POLL_INTERVAL:
                self._stamp_poll("hf_papers")
                try:
                    self.alerts.check_paper_alerts(source_tag="hf")
                except Exception as e:
                    EVENTS.error("poll", f"hf err: {type(e).__name__}")

            arxiv_gap = (
                config.ARXIV_WINDOW_POLL_INTERVAL
                if papers.is_arxiv_release_window(now_dt)
                else config.ARXIV_DAY_POLL_INTERVAL
            )
            if papers.should_use_day_poll(now_dt) and (now_ts - self._last_poll["arxiv"] >= arxiv_gap):
                self._stamp_poll("arxiv")
                try:
                    self.alerts.check_paper_alerts(source_tag="arxiv")
                except Exception as e:
                    EVENTS.error("poll", f"arxiv err: {type(e).__name__}")

            if now_ts - self._last_poll["github"] >= config.GITHUB_POLL_INTERVAL:
                self._stamp_poll("github")
                try:
                    self.alerts.check_github_alerts()
                except Exception as e:
                    EVENTS.error("poll", f"github err: {type(e).__name__}")

            if now_ts - self._last_poll["scholar"] >= config.SCHOLAR_POLL_INTERVAL:
                self._stamp_poll("scholar")
                try:
                    self.alerts.check_scholar_alerts()
                except Exception as e:
                    EVENTS.error("poll", f"scholar err: {type(e).__name__}")

            if now_ts - self._last_poll["watch"] >= config.REPO_WATCH_POLL_INTERVAL:
                self._stamp_poll("watch")
                try:
                    self.alerts.check_repo_and_code_watches()
                except Exception as e:
                    EVENTS.error("poll", f"watch err: {type(e).__name__}")

            if now_ts - self._last_poll["ddl"] >= config.DDL_CHECK_INTERVAL:
                self._stamp_poll("ddl")
                try:
                    self.alerts.check_conference_ddls()
                except Exception as e:
                    EVENTS.error("poll", f"ddl err: {type(e).__name__}")

            if now_ts - self._last_poll["prune"] >= 6 * 3600:
                self._stamp_poll("prune")
                self.state.prune()
        finally:
            self._run_lock.release()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return

        def _loop() -> None:
            EVENTS.info("sched", "Scheduler started (tick=30s, UTC+8)")
            # Brief warm-up delay so Stream connects first
            if self._stop.wait(5):
                return
            while not self._stop.is_set():
                try:
                    self._tick()
                except Exception as e:
                    EVENTS.error("sched", f"Tick error: {type(e).__name__}: {e}")
                self._stop.wait(config.SCHEDULER_TICK_SECONDS)

        self._thread = threading.Thread(target=_loop, name="KunResearchScheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
