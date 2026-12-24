# -*- coding: utf-8 -*-
"""DingTalk Stream listener + direct proactive batchSend + natural language router (chat, live search, full-text analysis)."""
from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

import dingtalk_stream
from dingtalk_stream import AckMessage, ChatbotHandler, ChatbotMessage, Credential, DingTalkStreamClient

import config
from llm_service import LLMService, QuotaExceededError
from proxy_net import EVENTS, clear_process_proxy_env_for_dingtalk, direct_session, probe_proxy_and_dingtalk
from secret_store import get_active_store_label, get_secret
from sources import github_hot, news, papers, resets
from state_store import StateStore


def split_markdown(text: str, max_chars: int = config.DINGTALK_MAX_CHARS) -> List[str]:
    """Split long Markdown into paragraph-aware chunks each <= max_chars."""
    clean = (text or "").strip()
    if not clean:
        return []
    if len(clean) <= max_chars:
        return [clean]

    chunks: List[str] = []
    paragraphs = clean.split("\n\n")
    cur = ""
    for para in paragraphs:
        candidate = f"{cur}\n\n{para}" if cur else para
        if len(candidate) <= max_chars:
            cur = candidate
            continue
        if cur:
            chunks.append(cur)
            cur = ""
        if len(para) <= max_chars:
            cur = para
            continue
        # Paragraph itself exceeds max_chars -> split by line, then hard slice
        for line in para.splitlines():
            cand2 = f"{cur}\n{line}" if cur else line
            if len(cand2) <= max_chars:
                cur = cand2
            else:
                if cur:
                    chunks.append(cur)
                    cur = ""
                while len(line) > max_chars:
                    chunks.append(line[:max_chars])
                    line = line[max_chars:]
                cur = line
    if cur:
        chunks.append(cur)
    return chunks


class DingTalkSender:
    """Direct (proxy-bypassed) oToMessages/batchSend client with token caching & JSON error checks."""

    def __init__(self):
        self._lock = threading.Lock()
        self._token: str = ""
        self._expires_at: float = 0.0

    def _get_token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._expires_at - 120:
                return self._token
            app_key = get_secret("DINGTALK_CLIENT_ID")
            app_secret = get_secret("DINGTALK_CLIENT_SECRET")
            if not app_key or not app_secret:
                raise RuntimeError("DingTalk credentials missing")
            r = direct_session.post(
                f"{config.DINGTALK_API_BASE}/v1.0/oauth2/accessToken",
                json={"appKey": app_key, "appSecret": app_secret},
                timeout=15,
            )
            if r.status_code != 200:
                raise RuntimeError(f"DingTalk token HTTP {r.status_code}: {r.text[:160]}")
            data = r.json()
            tok = data.get("accessToken")
            if not tok:
                raise RuntimeError(f"DingTalk token JSON missing accessToken: {data}")
            self._token = str(tok)
            self._expires_at = time.time() + int(data.get("expireIn") or 7200)
            return self._token

    def send_markdown(self, markdown_text: str, title: str = "KunResearch") -> bool:
        user_id = get_secret("DINGTALK_USER_ID")
        robot_code = get_secret("DINGTALK_ROBOT_CODE")
        if not user_id or not robot_code:
            EVENTS.error("dingtalk", "Missing USER_ID or ROBOT_CODE")
            return False

        chunks = split_markdown(markdown_text, max_chars=config.DINGTALK_MAX_CHARS)
        if not chunks:
            return False
        total = len(chunks)
        for idx, chunk in enumerate(chunks, 1):
            chunk_title = title if total == 1 else f"{title} ({idx}/{total})"
            try:
                tok = self._get_token()
                payload = {
                    "robotCode": robot_code,
                    "userIds": [user_id],
                    "msgKey": "sampleMarkdown",
                    "msgParam": json.dumps({"title": chunk_title, "text": chunk}, ensure_ascii=False),
                }
                r = direct_session.post(
                    f"{config.DINGTALK_API_BASE}/v1.0/robot/oToMessages/batchSend",
                    headers={"x-acs-dingtalk-access-token": tok, "Content-Type": "application/json"},
                    json=payload,
                    timeout=15,
                )
                if r.status_code != 200:
                    EVENTS.error("dingtalk", f"batchSend HTTP {r.status_code}: {r.text[:140]}")
                    return False
                body = r.json()
                if body.get("code") or body.get("errcode"):
                    EVENTS.error("dingtalk", f"batchSend err JSON: {body}")
                    return False
                invalid = body.get("invalidStaffIdList") or []
                if invalid:
                    EVENTS.error("dingtalk", f"Invalid staffId: {invalid}")
                    return False
            except Exception as e:
                EVENTS.error("dingtalk", f"batchSend exception: {type(e).__name__}: {e}")
                return False
        return True

    def send_group_markdown(self, open_conversation_id: str, markdown_text: str, title: str = "KunResearch") -> bool:
        """Send proactive Markdown to a bound internal group via /v1.0/robot/groupMessages/send (direct)."""
        robot_code = get_secret("DINGTALK_ROBOT_CODE")
        conv_id = (open_conversation_id or "").strip()
        if not robot_code or not conv_id:
            EVENTS.error("dingtalk", "Missing ROBOT_CODE or openConversationId for group send")
            return False

        chunks = split_markdown(markdown_text, max_chars=config.DINGTALK_MAX_CHARS)
        if not chunks:
            return False
        total = len(chunks)
        for idx, chunk in enumerate(chunks, 1):
            chunk_title = title if total == 1 else f"{title} ({idx}/{total})"
            try:
                tok = self._get_token()
                payload = {
                    "robotCode": robot_code,
                    "openConversationId": conv_id,
                    "msgKey": "sampleMarkdown",
                    "msgParam": json.dumps({"title": chunk_title, "text": chunk}, ensure_ascii=False),
                }
                r = direct_session.post(
                    f"{config.DINGTALK_API_BASE}/v1.0/robot/groupMessages/send",
                    headers={"x-acs-dingtalk-access-token": tok, "Content-Type": "application/json"},
                    json=payload,
                    timeout=15,
                )
                if r.status_code != 200:
                    EVENTS.error("dingtalk", f"groupSend HTTP {r.status_code}: {r.text[:140]}")
                    return False
                body = r.json()
                if body.get("code") or body.get("errcode"):
                    EVENTS.error("dingtalk", f"groupSend err JSON: {body}")
                    return False
            except Exception as e:
                EVENTS.error("dingtalk", f"groupSend exception: {type(e).__name__}: {e}")
                return False
        return True

    def send_push(self, markdown_text: str, title: str = "KunResearch", state: Optional[StateStore] = None) -> bool:
        """Route proactive reports/alerts to bound group, DM, or both (with safe fallback to DM)."""
        target = state.get_push_target() if state else {"group_id": "", "also_dm": False}
        gid = target.get("group_id") or ""
        also_dm = bool(target.get("also_dm", False))

        if not gid:
            return self.send_markdown(markdown_text, title=title)

        ok_group = self.send_group_markdown(gid, markdown_text, title=title)
        if also_dm:
            ok_dm = self.send_markdown(markdown_text, title=title)
            return ok_group or ok_dm
        if not ok_group:
            EVENTS.warn("dingtalk", "Bound group push failed; falling back to DM")
            return self.send_markdown(markdown_text, title=title)
        return True


def _cn_index_to_int(text: str) -> Optional[int]:
    m = re.search(r"第\s*(\d+|[一二三四五六七八九十])\s*[篇条个]", text)
    if not m:
        return None
    raw = m.group(1)
    if raw.isdigit():
        return int(raw)
    cn_map = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    return cn_map.get(raw)


class ConversationRouter:
    """Thread-safe handler for rules + LLM routing + live search + full-text paper/repo analysis + free chat."""

    def __init__(
        self,
        state: StateStore,
        llm: LLMService,
        sender: DingTalkSender,
        memory_cache: Dict[str, Any],
        report_runners: Dict[str, Callable[[bool], str]],
        poll_timestamps_fn: Callable[[], Dict[str, str]],
    ):
        self.state = state
        self.llm = llm
        self.sender = sender
        self.memory_cache = memory_cache
        self.report_runners = report_runners
        self.poll_timestamps_fn = poll_timestamps_fn
        self._histories: Dict[str, List[Dict[str, str]]] = {}
        self._lock = threading.Lock()

    def _add_turn(self, session_key: str, user_text: str, assistant_text: str) -> None:
        with self._lock:
            hist = self._histories.pop(session_key, [])
            hist.append({"role": "user", "content": user_text})
            hist.append({"role": "assistant", "content": assistant_text[:2400]})
            max_items = config.CHAT_MAX_TURNS * 2
            if len(hist) > max_items:
                hist = hist[-max_items:]
            self._histories[session_key] = hist
            # Keep memory bounded even across many group members
            while len(self._histories) > 30:
                oldest = next(iter(self._histories))
                self._histories.pop(oldest, None)

    def _get_history(self, session_key: str) -> List[Dict[str, str]]:
        with self._lock:
            return list(self._histories.get(session_key, []))

    def clear_history(self, session_key: str = "dm") -> str:
        with self._lock:
            self._histories.pop(session_key, None)
        return "已清空你的内存对话上下文（不会落盘任何历史记录）。"

    def _build_status_report(self) -> str:
        st = self.state.summary_stats()
        net = probe_proxy_and_dingtalk()
        toggles = st["toggles"]
        c = st["counters"]
        sched = st["schedule"]
        polls = self.poll_timestamps_fn()
        pt = self.state.get_push_target()
        if pt["group_id"]:
            gname = pt["group_title"] or pt["group_id"][:12]
            push_label = f"群聊`{gname}`" + (" + 私聊" if pt["also_dm"] else "")
        else:
            push_label = "仅私聊"
        recent_ev = EVENTS.recent(8)
        ev_block = "\n".join(f"  - `{e}`" for e in recent_ev) if recent_ev else "  - 暂无异常/事件"
        return "\n".join([
            "## KunResearch 运行状态",
            f"- **时间**：{datetime.now(config.TZ_CN).strftime('%Y-%m-%d %H:%M:%S')} (UTC+8)",
            f"- **凭证存储**：{get_active_store_label()}",
            f"- **网络探测**：代理 `{net.get('proxy_port')}` | OpenAI `{net.get('proxy_openai', '跳过')}` | 钉钉 `{net.get('dingtalk_direct')}`",
            f"- **主动推送目标**：{push_label}",
            f"- **配置档案**：`{config.ACTIVE_PROFILE_NAME}` | **模型（三层路由）**：FAST `{config.FAST_MODEL}` | STD `{config.STANDARD_MODEL}` | PRO `{config.PRO_MODEL}`",
            f"- **今日额度**：日报FAST `{c['report_fast']}/{config.REPORT_FAST_LIMIT}` | 速报FAST `{c['alert_fast']}/{config.ALERT_FAST_LIMIT}` | 对话FAST `{c['chat_fast']}/{config.CHAT_FAST_LIMIT}` | 群访客 `{c.get('guest_chat', 0)}/{config.GROUP_GUEST_DAILY_LIMIT}` | Reset `{c['reset_llm']}/{config.RESET_LLM_DAILY_LIMIT}` | PRO `{c['pro']}/{config.DAILY_PRO_LIMIT}`",
            f"- **P1 即时速报**：今日 `{c['p1_alerts']}/{config.MAX_DAILY_P1_ALERTS}` 条 | **群聊访客**：`{'开放' if config.GROUP_CHAT_ALLOW_GUESTS else '仅本人'}`（访客PRO=`{config.GROUP_GUEST_ALLOW_PRO}`）",
            f"- **开关状态（跨重启记住）**：即时速报=`{'暂停' if toggles['alerts_paused'] else '开启'}` | Reset监控=`{'暂停' if toggles['reset_paused'] else '开启'}` | 定时推送=`{'暂停' if toggles['schedule_paused'] else '开启'}` | 免打扰=`{'开启' if toggles['quiet_hours_enabled'] else '关闭'}`",
            f"- **常规汇报最近完成**：AI `{sched['ai'] or '无'}` | 论文 `{sched['paper'] or '无'}` | GitHub(3天) `{sched['github'] or '无'}`",
            f"- **各路最近轮询**：" + " | ".join(f"{k}`{v}`" for k, v in polls.items()),
            f"- **state.json**：`{st['size_kb']} KB`（指纹 `{st['seen_count']}` 条，Repo快照 `{st['repo_snapshots']}` 条；零 `.log` / 零 PDF）",
            "- **内存最近事件**：",
            ev_block,
        ])

    def _rule_match(
        self,
        text: str,
        is_admin: bool = True,
        session_key: str = "dm",
        group_ctx: Optional[Dict[str, str]] = None,
    ) -> Optional[str]:
        t = text.strip()
        low = t.lower()
        bucket = "chat" if is_admin else "guest_chat"
        allow_pro = True if is_admin else config.GROUP_GUEST_ALLOW_PRO

        if t in ("清空对话", "重置对话", "/clear"):
            return self.clear_history(session_key)

        # Group proactive push binding (admin only)
        if any(k in t for k in ("绑定本群推送", "推送到本群", "定时发本群", "发到本群", "同时推送本群和私聊", "双端推送", "解绑群推送", "恢复私聊推送", "只推私聊")):
            if not is_admin:
                return "该指令仅限机器人管理员使用。"
            if any(k in t for k in ("解绑群推送", "恢复私聊推送", "只推私聊")):
                self.state.set_push_target("", "", also_dm=False)
                return "已解绑群推送，所有定时汇报与 P0/P1 速报恢复为**仅私聊推送**。"
            if not group_ctx or not group_ctx.get("group_id"):
                return "请在你想接收推送的**群聊里** `@KunResearch 绑定本群推送`。"
            gid = group_ctx["group_id"]
            gtitle = group_ctx.get("group_title") or "当前群聊"
            also_dm = any(k in t for k in ("同时推送", "双端推送"))
            self.state.set_push_target(gid, gtitle, also_dm=also_dm)
            mode_txt = "**本群 + 你的私聊（双端）**" if also_dm else "**仅本群**"
            return f"已绑定推送目标：{mode_txt}（群：`{gtitle}`，重启后保持）。\n后续定时日报与 P0/P1 速报都会自动发送到这里。"

        # Persisted control toggles (admin only)
        admin_only_reply = "该指令仅限机器人管理员使用；你可以直接提问、搜 GitHub/arXiv 或贴链接让我分析。"
        if any(k in t for k in ("暂停即时速报", "暂停快报", "恢复即时速报", "开启即时速报", "恢复快报", "暂停重置监控", "恢复重置监控", "暂停定时", "恢复定时", "开启定时", "开启免打扰", "关闭免打扰")) or any(k in low for k in ("暂停reset", "暂停 reset", "恢复reset", "恢复 reset", "开启reset")):
            if not is_admin:
                return admin_only_reply
            if "暂停即时速报" in t or "暂停快报" in t:
                self.state.set_toggle("alerts_paused", True)
                return "已暂停 P1 即时速报（已写入 `state.json`，重启后保持）。"
            if "恢复即时速报" in t or "开启即时速报" in t or "恢复快报" in t:
                self.state.set_toggle("alerts_paused", False)
                return "已恢复 P1 即时速报（已写入 `state.json`，重启后保持）。"
            if "暂停reset" in low or "暂停 reset" in low or "暂停重置监控" in t:
                self.state.set_toggle("reset_paused", True)
                return "已暂停 P0 Reset 监控（重启后保持）。"
            if "恢复reset" in low or "恢复 reset" in low or "开启reset" in low or "恢复重置监控" in t:
                self.state.set_toggle("reset_paused", False)
                return "已恢复 P0 Reset 监控（重启后保持）。"
            if "暂停定时推送" in t or "暂停定时" in t:
                self.state.set_toggle("schedule_paused", True)
                return "已暂停轨道 B 定时推送（重启后保持）。"
            if "恢复定时推送" in t or "开启定时推送" in t or "恢复定时" in t:
                self.state.set_toggle("schedule_paused", False)
                return "已恢复轨道 B 定时推送（重启后保持）。"
            if "开启免打扰" in t:
                self.state.set_toggle("quiet_hours_enabled", True)
                return f"已开启免打扰时段 `{config.QUIET_HOURS[0]}–{config.QUIET_HOURS[1]}`（重启后保持；P0 穿透={config.QUIET_HOURS_ALLOW_P0}）。"
            if "关闭免打扰" in t:
                self.state.set_toggle("quiet_hours_enabled", False)
                return "已关闭免打扰时段（重启后保持）。"

        # Status (admin only — avoids exposing local proxy/paths/quotas)
        if any(k in t for k in ("状态", "在线吗", "代理通不通", "监控正常吗")) and len(t) <= 18:
            if not is_admin:
                return "在线呢！直接 `@KunResearch` 提问、让我联网搜资料/GitHub/arXiv，或发论文链接给我分析就行。"
            return self._build_status_report()

        # Quick zero-LLM Beijing time check
        if any(k in t for k in ("现在几点", "现在什么时间", "当前时间", "今天几号", "今天星期几", "今天周几")) and len(t) <= 18:
            dt = datetime.now(config.TZ_CN)
            wd = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")[dt.weekday()]
            return f"现在是北京时间 **{dt.strftime('%Y-%m-%d %H:%M:%S')}**（{wd}）。"

        # Direct arXiv link / ID analysis (in-memory full text!)
        aid = papers.extract_arxiv_id(t)
        if aid and ("arxiv" in low or any(k in t for k in ("分析", "精读", "看看", "解读", "总结", "对比", "论文"))):
            return self._handle_arxiv_fulltext(aid, t, session_key=session_key, bucket=bucket, allow_pro=allow_pro)

        # Direct GitHub repo URL analysis (in-memory README!)
        repo_full = github_hot.extract_repo_full_name(t)
        if repo_full and len(t) < 260:
            return self._handle_github_repo_url(repo_full, t, session_key=session_key, bucket=bucket, allow_pro=allow_pro)

        # Preset triggers (short clear commands; never mark scheduled task complete)
        if any(k in low for k in ("reset", "重置")) and any(k in t for k in ("查", "有没", "最新", "现在", "状态")):
            payload = resets.fetch_all_reset_candidates()
            return resets.format_reset_status_snapshot(payload)
        if ("最新" in t or "跑一下" in t or "总结" in t) and ("ai 资讯" in low or "ai资讯" in low or "资讯" in t) and len(t) <= 20:
            if not is_admin:
                return admin_only_reply
            return self.report_runners["ai"](False)
        if ("跑一下" in t or "看看" in t or "总结" in t) and "论文" in t and len(t) <= 16:
            if not is_admin:
                return admin_only_reply
            return self.report_runners["papers"](False)
        if ("最近" in t or "看看" in t or "跑一下" in t) and "github" in low and "热点" in t and len(t) <= 22:
            if not is_admin:
                return admin_only_reply
            return self.report_runners["github"](False)

        # Explicit deep read of cached Nth paper
        idx = _cn_index_to_int(t)
        if idx is not None and any(k in t for k in ("精读", "深度", "详细")):
            return self._handle_deep_read_index(idx, t, session_key=session_key, bucket=bucket, allow_pro=allow_pro)

        return None

    def _handle_arxiv_fulltext(
        self,
        arxiv_id: str,
        user_text: str,
        session_key: str = "dm",
        bucket: str = "chat",
        allow_pro: bool = True,
    ) -> str:
        meta, full_text, mode = papers.fetch_arxiv_fulltext(arxiv_id)
        if not meta and not full_text:
            return f"未能拉取 arXiv `{arxiv_id}` 的信息（请确认 ID 或网络连通性）。"
        title = meta["title"] if meta else arxiv_id
        url = meta["url"] if meta else f"https://arxiv.org/abs/{arxiv_id}"
        reply = self.llm.deep_analyze_paper(
            title, url, full_text, mode, user_question=user_text, bucket=bucket, allow_pro=allow_pro
        )
        self.memory_cache["last_analyzed"] = {"title": title, "url": url, "summary": reply[:1500]}
        self._add_turn(session_key, user_text, reply)
        return reply

    def _handle_github_repo_url(
        self,
        full_name: str,
        user_text: str,
        session_key: str = "dm",
        bucket: str = "chat",
        allow_pro: bool = True,
    ) -> str:
        meta, readme = github_hot.fetch_repo_readme(full_name)
        if not meta and not readme:
            return f"未能拉取 GitHub 仓库 `{full_name}`（可能为私有仓库或触发限流）。"
        reply = self.llm.analyze_github_repo(
            meta, readme, user_question=user_text, bucket=bucket, allow_pro=allow_pro
        )
        self.memory_cache["last_analyzed"] = {"title": full_name, "url": f"https://github.com/{full_name}", "summary": reply[:1500]}
        self._add_turn(session_key, user_text, reply)
        return reply

    def _handle_deep_read_index(
        self,
        idx: int,
        user_text: str,
        session_key: str = "dm",
        bucket: str = "chat",
        allow_pro: bool = True,
    ) -> str:
        # Prefer last search results if user asked about search items, else daily papers
        cached_papers = self.memory_cache.get("last_papers") or []
        cached_search = self.memory_cache.get("last_search") or []
        target = None
        if cached_search and 1 <= idx <= len(cached_search) and cached_search[idx - 1].get("kind") == "arxiv":
            target = cached_search[idx - 1]
        elif cached_papers and 1 <= idx <= len(cached_papers):
            target = cached_papers[idx - 1]
        elif cached_search and 1 <= idx <= len(cached_search):
            item = cached_search[idx - 1]
            if item.get("kind") == "github":
                return self._handle_github_repo_url(
                    item["full_name"], user_text, session_key=session_key, bucket=bucket, allow_pro=allow_pro
                )
            return self._handle_free_chat(user_text, use_pro=allow_pro, session_key=session_key, bucket=bucket, allow_pro=allow_pro)
        if not target:
            return f"内存缓存中暂无第 {idx} 篇论文（可以直接粘贴 arXiv 链接让我分析）。"

        aid = target.get("arxiv_id") or papers.extract_arxiv_id(target.get("url", ""))
        if aid:
            return self._handle_arxiv_fulltext(aid, user_text, session_key=session_key, bucket=bucket, allow_pro=allow_pro)
        reply = self.llm.deep_analyze_paper(
            target["title"], target["url"], target.get("summary", ""), "cached_summary",
            user_question=user_text, bucket=bucket, allow_pro=allow_pro,
        )
        self._add_turn(session_key, user_text, reply)
        return reply

    def _context_note(self) -> str:
        parts: List[str] = []
        last_search = self.memory_cache.get("last_search") or []
        if last_search:
            parts.append("最近检索结果：\n" + "\n".join(
                f"{i+1}. {it.get('title') or it.get('full_name')} | {it.get('url')} | {(it.get('summary') or it.get('description') or '')[:120]}"
                for i, it in enumerate(last_search[:8])
            ))
        last_papers = self.memory_cache.get("last_papers") or []
        if last_papers:
            parts.append("今日论文缓存：\n" + "\n".join(
                f"{i+1}. {p.get('title')} | {p.get('url')} | {p.get('summary','')[:120]}"
                for i, p in enumerate(last_papers[:6])
            ))
        last_alerts = self.memory_cache.get("recent_alerts") or []
        if last_alerts:
            parts.append("最近快报：\n" + "\n".join(
                f"- {a.get('badge')}: {a.get('title')} | {a.get('url')}" for a in last_alerts[:5]
            ))
        return "\n\n".join(parts)

    def _handle_free_chat(
        self,
        user_text: str,
        use_pro: bool = False,
        session_key: str = "dm",
        bucket: str = "chat",
        allow_pro: bool = True,
    ) -> str:
        auto_pro = allow_pro and (use_pro or any(k in user_text.lower() for k in config.PRO_TRIGGER_KEYWORDS))
        hist_copy = self._get_history(session_key)
        reply, model_used = self.llm.free_chat(
            hist_copy, user_text, context_note=self._context_note(), use_pro=auto_pro, bucket=bucket
        )
        self._add_turn(session_key, user_text, reply)
        footer = f"\n\n---\n*model: `{model_used}`*" if auto_pro else ""
        return reply + footer

    def handle_message(
        self,
        user_text: str,
        is_admin: bool = True,
        session_key: str = "dm",
        group_ctx: Optional[Dict[str, str]] = None,
    ) -> str:
        text = (user_text or "").strip()
        if not text:
            return "暂仅支持文字消息，请直接输入问题或发送论文/GitHub 链接。"
        bucket = "chat" if is_admin else "guest_chat"
        allow_pro = True if is_admin else config.GROUP_GUEST_ALLOW_PRO
        try:
            rule_reply = self._rule_match(text, is_admin=is_admin, session_key=session_key, group_ctx=group_ctx)
            if rule_reply is not None:
                return rule_reply

            # LLM intent router for natural language queries & live searches
            intent = self.llm.classify_intent(text, bucket=bucket)
            action = intent["action"]
            q = intent.get("query") or text
            EVENTS.info("router", f"admin={is_admin} intent={action} pro={intent.get('use_pro')}")

            if action == "status":
                if not is_admin:
                    return "在线呢！直接 `@KunResearch` 提问、让我搜 GitHub/arXiv，或发论文链接给我分析就行。"
                return self._build_status_report()
            if action == "trigger_reset":
                return resets.format_reset_status_snapshot(resets.fetch_all_reset_candidates())
            if action in ("trigger_news", "trigger_papers", "trigger_github") and not is_admin:
                return "预设日报汇总仅限管理员触发；你可以直接让我帮你搜某个主题的新闻/论文/GitHub 项目。"
            if action == "trigger_news":
                return self.report_runners["ai"](False)
            if action == "trigger_papers":
                return self.report_runners["papers"](False)
            if action == "trigger_github":
                return self.report_runners["github"](False)
            if action == "search_github":
                res = github_hot.search_github(
                    q, sort=intent.get("sort") or "stars", days=intent.get("days"), max_results=8
                )
                self.memory_cache["last_search"] = res
                reply = self.llm.summarize_search_results("github", text, res, bucket=bucket)
                self._add_turn(session_key, text, reply)
                return reply
            if action == "search_arxiv":
                res = papers.search_arxiv(q, max_results=6)
                self.memory_cache["last_search"] = res
                reply = self.llm.summarize_search_results("arxiv", text, res, bucket=bucket)
                self._add_turn(session_key, text, reply)
                return reply
            if action == "search_news":
                res = news.search_news(q, max_results=8)
                self.memory_cache["last_search"] = res
                reply = self.llm.summarize_search_results("news", text, res, bucket=bucket)
                self._add_turn(session_key, text, reply)
                return reply
            if action == "web_search":
                if not config.WEB_SEARCH_ENABLED:
                    return self._handle_free_chat(
                        text, use_pro=False, session_key=session_key, bucket=bucket, allow_pro=allow_pro
                    )
                reply = self.llm.web_search_answer(
                    user_query=text, search_query=q, bucket=bucket, history=self._get_history(session_key)
                )
                self._add_turn(session_key, text, reply)
                return reply
            if action == "deep_read" and isinstance(intent.get("index"), int):
                return self._handle_deep_read_index(
                    intent["index"], text, session_key=session_key, bucket=bucket, allow_pro=allow_pro
                )

            return self._handle_free_chat(
                text, use_pro=bool(intent.get("use_pro")), session_key=session_key, bucket=bucket, allow_pro=allow_pro
            )

        except QuotaExceededError as qe:
            if not is_admin:
                return f"今日群聊访客体验额度已用完（{config.GROUP_GUEST_DAILY_LIMIT} 次/天），明天零点恢复。"
            return f"⚠️ 今日额度熔断：{qe}\n常规日报与 P0 重置告警不受此影响；可明日零点重置或在 `config.py` 调整上限。"
        except Exception as e:
            EVENTS.error("router", f"{type(e).__name__}: {e}")
            return f"⚠️ 处理请求时出现异常：`{type(e).__name__}: {str(e)[:200]}`"


class KunResearchChatbotHandler(ChatbotHandler):
    def __init__(self, router: ConversationRouter, allowed_user_id: str, sender: DingTalkSender):
        super().__init__()
        self.router = router
        self.allowed_user_id = allowed_user_id
        self.sender = sender

    def _send_webhook_markdown(self, incoming: ChatbotMessage, markdown_text: str, title: str = "KunResearch") -> bool:
        """Send single or multi-chunk Markdown back to the exact origin chat (group or DM) directly."""
        webhook = getattr(incoming, "session_webhook", None)
        if not webhook:
            return False
        chunks = split_markdown(markdown_text, max_chars=config.DINGTALK_MAX_CHARS)
        if not chunks:
            return False
        total = len(chunks)
        is_group = str(getattr(incoming, "conversation_type", "1")) == "2"
        sender_id = getattr(incoming, "sender_staff_id", None)
        for idx, chunk in enumerate(chunks, 1):
            chunk_title = title if total == 1 else f"{title} ({idx}/{total})"
            payload: Dict[str, Any] = {
                "msgtype": "markdown",
                "markdown": {"title": chunk_title, "text": chunk},
            }
            if is_group and idx == 1 and sender_id:
                payload["at"] = {"atUserIds": [sender_id]}
            try:
                r = direct_session.post(webhook, json=payload, timeout=15)
                if r.status_code != 200:
                    EVENTS.error("dingtalk", f"webhook HTTP {r.status_code}: {r.text[:140]}")
                    return False
                body = r.json()
                if body.get("errcode", 0) != 0:
                    EVENTS.error("dingtalk", f"webhook err JSON: {body}")
                    return False
            except Exception as e:
                EVENTS.error("dingtalk", f"webhook exception: {type(e).__name__}: {e}")
                return False
        return True

    async def process(self, callback: dingtalk_stream.CallbackMessage):
        try:
            incoming = ChatbotMessage.from_dict(callback.data)
            sender_id = getattr(incoming, "sender_staff_id", None) or getattr(incoming, "sender_id", None) or ""
            is_group = str(getattr(incoming, "conversation_type", "1")) == "2"
            conv_id = str(getattr(incoming, "conversation_id", None) or callback.data.get("openConversationId") or "")
            is_admin = bool(self.allowed_user_id and sender_id == self.allowed_user_id)

            if not is_admin:
                if not is_group:
                    EVENTS.info("dingtalk", "Ignored DM from unauthorized sender")
                    return AckMessage.STATUS_OK, "ignored"
                if not config.GROUP_CHAT_ALLOW_GUESTS:
                    EVENTS.info("dingtalk", "Ignored group guest (allow_guests=False)")
                    return AckMessage.STATUS_OK, "ignored"
                if config.GROUP_ALLOWED_CONVERSATION_IDS and conv_id not in config.GROUP_ALLOWED_CONVERSATION_IDS:
                    EVENTS.info("dingtalk", "Ignored group not in allowlist")
                    return AckMessage.STATUS_OK, "ignored"

            # Null-safe extraction for non-text messages
            text_obj = getattr(incoming, "text", None)
            raw_text = getattr(text_obj, "content", None) if text_obj is not None else None
            if not raw_text or not str(raw_text).strip():
                await asyncio.to_thread(self._send_webhook_markdown, incoming, "当前仅支持文字/链接消息，请发文本提问。", "KunResearch")
                return AckMessage.STATUS_OK, "non_text"

            session_key = f"group:{conv_id or 'default'}:{sender_id or 'guest'}" if is_group else "dm"
            group_ctx = None
            if is_group and conv_id:
                group_ctx = {
                    "group_id": conv_id,
                    "group_title": str(getattr(incoming, "conversation_title", None) or callback.data.get("conversationTitle") or ""),
                }
            # Offload ALL network/scraping/LLM calls from asyncio event loop
            reply = await asyncio.to_thread(
                self.router.handle_message, str(raw_text).strip(), is_admin, session_key, group_ctx
            )

            if is_group:
                ok = await asyncio.to_thread(self._send_webhook_markdown, incoming, reply, "KunResearch")
                # Only fall back to admin DM when the sender IS the admin (never leak guest replies to DM)
                if not ok and is_admin:
                    EVENTS.warn("dingtalk", "Group webhook failed; falling back to DM batchSend")
                    await asyncio.to_thread(self.sender.send_markdown, reply, "KunResearch 群回复回退")
            elif len(reply) > 1500:
                ok = await asyncio.to_thread(self.sender.send_markdown, reply, "KunResearch 回复")
                if not ok:
                    await asyncio.to_thread(self._send_webhook_markdown, incoming, reply, "KunResearch")
            else:
                ok = await asyncio.to_thread(self._send_webhook_markdown, incoming, reply, "KunResearch")
                if not ok:
                    await asyncio.to_thread(self.sender.send_markdown, reply, "KunResearch 回复")
            return AckMessage.STATUS_OK, "OK"
        except Exception as e:
            EVENTS.error("dingtalk", f"Handler error: {type(e).__name__}: {e}")
            return AckMessage.STATUS_OK, "error"


def run_stream_forever(router: ConversationRouter, sender: DingTalkSender) -> None:
    """Start DingTalk Stream client forcing direct connection (never via 7897)."""
    clear_process_proxy_env_for_dingtalk()
    client_id = get_secret("DINGTALK_CLIENT_ID")
    client_secret = get_secret("DINGTALK_CLIENT_SECRET")
    user_id = get_secret("DINGTALK_USER_ID")
    if not (client_id and client_secret and user_id):
        raise RuntimeError("DingTalk credentials missing — run setup_secrets.py first")

    cred = Credential(client_id, client_secret)
    client = DingTalkStreamClient(cred)
    handler = KunResearchChatbotHandler(router, user_id, sender)
    client.register_callback_handler(ChatbotMessage.TOPIC, handler)
    EVENTS.info("dingtalk", "Starting DingTalk Stream client (direct mode)...")
    client.start_forever()
