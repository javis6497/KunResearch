# -*- coding: utf-8 -*-
"""OpenAI LLM service with isolated daily quotas, scoring prompts, intent routing, and reviewer-grade deep read."""
from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import config
from proxy_net import EVENTS, overseas_session
from secret_store import get_secret
from sources import web_search as ddg_search
from state_store import StateStore

def _build_baselines_str() -> str:
    return " / ".join(config.RESEARCH_BASELINES) if config.RESEARCH_BASELINES else "领域代表性基线"


def _build_deep_read_prompt() -> str:
    baselines = _build_baselines_str()
    takeaways = "\n".join(f"- {pt}" for pt in config.RESEARCH_TAKEAWAY_POINTS)
    return f"""你是一位顶会（CVPR/ICCV/RSS/CoRL/NeurIPS）资深审稿人，同时具备 Andrej Karpathy 的工程直觉与 Kaiming He 的第一性原理洞察。
请严格按以下结构用中文深度拆解用户提供的论文（优先基于全文；若仅有摘要则明确告知）：

### 1. Research Problem（核心问题）
明确这篇论文要解决的具体痛点与输入输出定义。

### 2. Prior Work（既有工作局限）
指出与代表性工作（如适用，主动对比 **{baselines}** 等基线）的核心差异。

### 3. Core Intuition（核心直觉）
用最直白的话说清“为什么这个想法能work / 关键洞察是什么”。

### 4. Method（方法与关键符号）
逐步拆解流水线、损失函数/优化目标、关键公式符号的物理含义与几何/力学直觉。

### 5. 事实分类与严谨性审视（严格区分四类）
- **原文明确陈述的事实**：...
- **实验直接验证的结论**：...
- **作者主张/推断但未充分证伪之处**：...
- **你的独立工程/审稿推断（局限与复现风险）**：...

### 6. 对本课题的直接借鉴价值
用户课题：{config.RESEARCH_SUMMARY}
具体分析其对以下方向的启发与可迁移模块：
{takeaways}

若信息不足或文中未提及某细节，请直接写“文中未提及”，绝不编造。"""


def _now_bjt_label() -> str:
    dt = datetime.now(config.TZ_CN)
    wd = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")[dt.weekday()]
    return dt.strftime(f"%Y-%m-%d %H:%M ({wd}, UTC+8)")


def _build_chat_system_prompt() -> str:
    baselines = _build_baselines_str()
    return (
        f"你是用户的私人科研与 AI 工程助手 {config.ASSISTANT_NAME}。当前北京时间：{_now_bjt_label()}。"
        "回复简洁、自然、直击要点，使用中文 Markdown；既能处理日常通用问答，也擅长科研与 AI 工程问题。"
        f"用户研究聚焦：{config.RESEARCH_SUMMARY}；关注基线：{baselines}。"
        "绝不编造不存在的论文细节、实时数据、链接或数字。"
    )


def _extract_json_obj(text: str) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    s = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.S | re.I)
    if m:
        s = m.group(1)
    else:
        start = s.find("{")
        end = s.rfind("}")
        if start != -1 and end > start:
            s = s[start : end + 1]
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


class QuotaExceededError(RuntimeError):
    pass


class LLMService:
    def __init__(self, state: StateStore):
        self.state = state

    def _check_and_reserve(self, bucket: str, use_pro: bool = False) -> None:
        counters = self.state.get_counters()
        if use_pro:
            if int(counters.get("pro", 0)) >= config.DAILY_PRO_LIMIT:
                raise QuotaExceededError(f"PRO_MODEL 今日额度已达上限 ({config.DAILY_PRO_LIMIT})")
            self.state.increment_counter("pro", 1)
            return

        if bucket == "reset":
            if int(counters.get("reset_llm", 0)) >= config.RESET_LLM_DAILY_LIMIT:
                raise QuotaExceededError(f"Reset LLM 今日额度已达上限 ({config.RESET_LLM_DAILY_LIMIT})")
            self.state.increment_counter("reset_llm", 1)
            return

        limit_map = {
            "report": ("report_fast", config.REPORT_FAST_LIMIT),
            "alert": ("alert_fast", config.ALERT_FAST_LIMIT),
            "chat": ("chat_fast", config.CHAT_FAST_LIMIT),
            "guest_chat": ("guest_chat", config.GROUP_GUEST_DAILY_LIMIT),
        }
        field, cap = limit_map.get(bucket, ("chat_fast", config.CHAT_FAST_LIMIT))
        if int(counters.get(field, 0)) >= cap:
            raise QuotaExceededError(f"FAST_MODEL [{bucket}] 今日额度已达上限 ({cap})")
        self.state.increment_counter(field, 1)

    def _chat_completion(
        self,
        messages: List[Dict[str, str]],
        bucket: str,
        use_pro: bool = False,
        tier: Optional[str] = None,
        temperature: float = 0.2,
        max_tokens: int = 1800,
    ) -> str:
        api_key = get_secret("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY 未配置，请先运行 setup_secrets.py")

        resolved_tier = tier or ("pro" if use_pro else "fast")
        self._check_and_reserve(bucket=bucket, use_pro=(resolved_tier == "pro"))
        model_map = {
            "fast": config.FAST_MODEL,
            "standard": config.STANDARD_MODEL,
            "pro": config.PRO_MODEL,
        }
        model = model_map.get(resolved_tier, config.FAST_MODEL)
        timeout = config.PRO_LLM_TIMEOUT if resolved_tier == "pro" else config.LLM_TIMEOUT

        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
        }
        # Reasoning / GPT-5 / GPT-6 models often reject temperature and require max_completion_tokens
        low_m = model.lower()
        is_reasoning = low_m.startswith(("o1", "o3", "o4", "gpt-5", "gpt-6"))
        if is_reasoning:
            payload["max_completion_tokens"] = max(max_tokens, 2000)
        else:
            payload["temperature"] = temperature
            payload["max_tokens"] = max_tokens

        r = overseas_session.post(
            f"{config.OPENAI_BASE_URL}/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=timeout,
        )
        if r.status_code != 200:
            EVENTS.error("llm", f"{model} HTTP {r.status_code}: {r.text[:140]}")
            raise RuntimeError(f"OpenAI API HTTP {r.status_code}: {r.text[:220]}")
        data = r.json()
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("OpenAI API returned empty choices")
        return (choices[0].get("message", {}).get("content") or "").strip()

    # --- Track A LLM Judges ---
    def judge_reset_event(self, item: Dict[str, Any]) -> Dict[str, Any]:
        prompt = (
            "判断下面这条消息是否是 **Codex / Gemini / Claude 的「未来即将重置」预告（scheduled / upcoming / watch 预警）**。\n"
            "【极其重要规则】：\n"
            "- **返回 true 的情况**：明确预告未来还没发生的额度重置（例如：`Tomorrow, we reset again`、`will reset by EOD`、`scheduled reset`、`ETA`、`active_watch`、`upcoming reset`、`明天重置`、`计划重置`、`即将重置`）。即使前半句顺带说上次重置完成了，只要后半句预告了下一次未来重置，也算 `true`！\n"
            "- **必须返回 false 的情况**：\n"
            "  1. **已经完成**的重置通知（例如：`Back to 100%`、`Reset landed`、`is done`、`all done`、`banked reset is online`、`has been activated`、`已重置`、`重置完成`）且没有预告下一次；\n"
            "  2. 教程、科普、软文、工具介绍、历史回顾、无关新闻。\n"
            "严格返回 JSON：\n"
            '{"is_upcoming_reset": true/false, "product": "Codex|Gemini|Claude|AI", '
            '"source_type": "官方计划/预告|追踪官方账号|AI预警预测|社区/聚合线索", '
            '"eta": "预计重置时间(未知则空字符串)", '
            '"summary": "中文一句话预告摘要(<=80字)", "confidence": 0.0-1.0}\n\n'
            f"来源: {item.get('source_name')} (tier={item.get('source_tier')}, type={item.get('raw_type')})\n"
            f"时间: {item.get('published_at')}\n"
            f"标题: {item.get('title')}\n"
            f"内容: {item.get('summary')}\n"
            f"链接: {item.get('url')}"
        )
        txt = self._chat_completion(
            [{"role": "system", "content": "你是精准的 AI 额度重置「预告」判别器（只放行未发生的未来预告，拦截已完成重置），只输出合法 JSON。"}, {"role": "user", "content": prompt}],
            bucket="reset",
            temperature=0.0,
            max_tokens=320,
        )
        parsed = _extract_json_obj(txt) or {}
        is_up = bool(parsed.get("is_upcoming_reset", parsed.get("is_real_reset", False)))
        return {
            "is_upcoming_reset": is_up,
            "is_real_reset": is_up,  # alias for compatibility
            "product": str(parsed.get("product") or item.get("product") or "AI"),
            "source_type": str(parsed.get("source_type") or ("AI预警预测" if item.get("raw_type") == "watch" else ("官方计划/预告" if item.get("raw_type") == "scheduled" else "社区/聚合线索"))),
            "eta": str(parsed.get("eta") or item.get("eta") or "")[:60],
            "summary": str(parsed.get("summary") or item.get("title") or "")[:120],
            "confidence": float(parsed.get("confidence") or 0.0),
        }

    def _pref_hint(self) -> str:
        prefs = self.state.get_preferences()
        parts = []
        if prefs["boost"]:
            parts.append("用户近期明确偏好：" + ", ".join(list(prefs["boost"].keys())[:10]))
        if prefs["mute"]:
            parts.append("用户明确不感兴趣/希望少推：" + ", ".join(list(prefs["mute"].keys())[:10]))
        return ("\n" + "；".join(parts) + "\n") if parts else ""

    def score_news_item(self, item: Dict[str, Any]) -> Dict[str, Any]:
        prompt = (
            "评估这条 AI 资讯是否值得**立刻打断用户推送即时快讯**（0-10 分）。\n"
            "高分(>=8.5)：重磅新模型/权重开源/重大定价或 API 变更/里程碑级垂直领域突破。\n"
            "低分(<7)：常规评论、二手搬运、旧闻回顾、小更新、营销软文。"
            f"{self._pref_hint()}\n"
            "严格返回 JSON：\n"
            '{"score": 0.0-10.0, "why_now": "一句话为何值得立刻看(<=50字)", "bullets": ["要点1", "要点2"]}\n\n'
            f"来源: {item.get('source')}\n时间: {item.get('published_at')}\n"
            f"标题: {item.get('title')}\n摘要: {item.get('summary')}\n本地特征: {','.join(item.get('local_reasons', []))}"
        )
        txt = self._chat_completion(
            [{"role": "system", "content": "你是严谨的 AI 资讯编辑，只输出合法 JSON。"}, {"role": "user", "content": prompt}],
            bucket="alert",
            temperature=0.1,
            max_tokens=360,
        )
        parsed = _extract_json_obj(txt) or {}
        return {
            "score": float(parsed.get("score") or 0.0),
            "why_now": str(parsed.get("why_now") or "")[:100],
            "bullets": [str(b)[:120] for b in (parsed.get("bullets") or [])[:3]],
        }

    def score_github_repo(self, repo: Dict[str, Any]) -> Dict[str, Any]:
        prompt = (
            f"评估这个 GitHub 仓库是否值得**立刻推送给关注「{config.RESEARCH_SUMMARY}」的 AI 开发者/研究者**（0-10 分）。\n"
            "排除空壳仓库、awesome 纯列表搬运、无代码占位。\n"
            "严格返回 JSON：\n"
            '{"score": 0.0-10.0, "is_real_project": true/false, "why_relevant": "一句话亮点(<=60字)", "summary": "中文简述(<=100字)"}\n\n'
            f"仓库: {repo.get('full_name')} | ⭐{repo.get('stars')} (Δ{repo.get('delta_stars', 0)}, {repo.get('rate_per_hr', 0)}/hr)\n"
            f"语言: {repo.get('language')} | 创建: {repo.get('created_at')} | Topics: {', '.join(repo.get('topics', [])[:8])}\n"
            f"简介: {repo.get('description')}"
        )
        txt = self._chat_completion(
            [{"role": "system", "content": "你是开源项目评估专家，只输出合法 JSON。"}, {"role": "user", "content": prompt}],
            bucket="alert",
            temperature=0.1,
            max_tokens=320,
        )
        parsed = _extract_json_obj(txt) or {}
        return {
            "score": float(parsed.get("score") or 0.0),
            "is_real_project": bool(parsed.get("is_real_project", True)),
            "why_relevant": str(parsed.get("why_relevant") or "")[:100],
            "summary": str(parsed.get("summary") or repo.get("description") or "")[:140],
        }

    def score_paper_item(self, paper: Dict[str, Any]) -> Dict[str, Any]:
        pub_date = (paper.get("published_at") or "")[:10] or "日期未知"
        prompt = (
            f"用户课题：{config.RESEARCH_SUMMARY}。\n"
            f"关注基线：{_build_baselines_str()}。"
            f"{self._pref_hint()}\n"
            "评估该论文是否值得**立刻打断推送（>=9.0 才推；超过 2 年的老论文不得超过 7 分）**（0-10 分）。\n"
            "严格返回 JSON：\n"
            '{"score": 0.0-10.0, "match_reason": "为何与课题高度契合(<=60字)", "core_contribution": "核心贡献(<=120字)"}\n\n'
            f"来源: {paper.get('source')} | 发表时间: {pub_date}\n标题: {paper.get('title')}\n摘要: {paper.get('summary', '')[:900]}"
        )
        txt = self._chat_completion(
            [{"role": "system", "content": "你是具身智能与手部重建领域审稿人，只输出合法 JSON。"}, {"role": "user", "content": prompt}],
            bucket="alert",
            temperature=0.1,
            max_tokens=360,
        )
        parsed = _extract_json_obj(txt) or {}
        return {
            "score": float(parsed.get("score") or 0.0),
            "match_reason": str(parsed.get("match_reason") or "")[:100],
            "core_contribution": str(parsed.get("core_contribution") or "")[:180],
        }

    # --- Track B Report Synthesizers ---
    def summarize_ai_news_report(self, items: List[Dict[str, Any]], alerted_titles: List[str]) -> str:
        digest_lines = [
            f"- [{it.get('published_bjt') or (it.get('published_at') or '')[:16]}] {it['title']} ({it.get('source','')}) | {it.get('summary','')[:180]} | {it['url']}"
            for it in items[:18]
        ]
        alerted_block = "\n".join(f"- {t}" for t in alerted_titles[:8]) if alerted_titles else "无"
        prompt = (
            "请整理**严格过去 24 小时内**的 **AI 资讯日报**（中文 Markdown，控制在 1800 字内；**每条必须标注发布时间**，绝不编造或混入往期旧闻），分板块：\n"
            "1. **大模型与重磅产品动态**（OpenAI/Gemini/Claude/DeepSeek/Kimi/MiniMax 等）\n"
            f"2. **{config.NEWS_SECTION_2_TITLE}**\n"
            "3. **一句简评 / 值得关注的风向**\n"
            "所有条目必须保留原文链接；不要重复详写「此前已快报」的条目（仅文末一行带过即可）。\n\n"
            f"此前已即时快报（仅简要提示，不要重复展开）：\n{alerted_block}\n\n"
            f"待整理候选（均已通过 24h 时间戳校验）：\n" + "\n".join(digest_lines)
        )
        return self._chat_completion(
            [{"role": "system", "content": _build_chat_system_prompt()}, {"role": "user", "content": prompt}],
            bucket="report",
            tier="standard",
            max_tokens=1600,
        )

    def summarize_paper_report(self, papers: List[Dict[str, Any]], alerted_titles: List[str]) -> str:
        lines = [
            f"{i+1}. [{p.get('source','arXiv')} | 发表时间: {p.get('_pubdate') or (p.get('published_at') or '')[:10] or '日期未知'}] {p['title']}\n   摘要: {p.get('summary','')[:500]}\n   链接: {p['url']}"
            for i, p in enumerate(papers[: config.PAPER_DAILY_TARGET])
        ]
        alerted_block = "；".join(alerted_titles[:6]) if alerted_titles else "无"
        prompt = (
            f"请生成今天的 **科研论文日报**（精选最多 {config.PAPER_DAILY_TARGET} 篇，**优先近 2 年尤其是新发表论文**，中文 Markdown，编号 `1, 2, 3...` 方便我回复「深度精读第 X 篇」）。\n"
            "每篇**必须**给出：\n"
            "- **标题（中英对照）+ 原文链接**\n"
            "- **发表时间**：严格照抄候选里的 `YYYY-MM-DD` 日期\n"
            f"- **定位与相关度**（S/A 级，说明与 {_build_baselines_str()} 及课题方向的关系）\n"
            "- **核心做法（2 句）**\n"
            "- **亮点 / 值得看的原因（1 句）**\n"
            f"文末附一行提示：`此前已快报：{alerted_block}` 及 `回复「深度精读第 X 篇」可触发全文/深度审稿级拆解`。\n\n"
            + "\n\n".join(lines)
        )
        return self._chat_completion(
            [{"role": "system", "content": _build_chat_system_prompt()}, {"role": "user", "content": prompt}],
            bucket="report",
            tier="standard",
            max_tokens=1800,
        )

    def summarize_github_report(self, new_repos: List[Dict[str, Any]], active_old: List[Dict[str, Any]]) -> str:
        new_lines = [
            f"- {r['full_name']} (⭐{r['stars']}, {r['language']}, 创建:{r['created_at'][:10]}) | {r['description'][:140]} | {r['url']}"
            for r in new_repos[:10]
        ]
        old_lines = [
            f"- {r['full_name']} (⭐{r['stars']}, 最近提交:{r['pushed_at'][:10]}) | {r['description'][:140]} | {r['url']}"
            for r in active_old[:8]
        ]
        prompt = (
            "请生成 **GitHub 热点专项汇报（3 日周期）**（中文 Markdown，控制在 1600 字内），分两块：\n"
            "1. **近 3–5 天新建飙升项目**\n"
            "2. **近期活跃的相关高星老项目（近 14 天有更新）**\n"
            f"每项给出 Star、一句话核心价值、对 AI 及「{config.RESEARCH_SUMMARY}」的实用点与链接。\n\n"
            f"### 新建飙升\n" + ("\n".join(new_lines) or "暂无") + "\n\n"
            f"### 活跃老项目\n" + ("\n".join(old_lines) or "暂无")
        )
        return self._chat_completion(
            [{"role": "system", "content": _build_chat_system_prompt()}, {"role": "user", "content": prompt}],
            bucket="report",
            tier="standard",
            max_tokens=1500,
        )

    # --- Intent Router & Interactive Chat / Live Search / Deep Read ---
    def classify_intent(self, user_text: str, bucket: str = "chat") -> Dict[str, Any]:
        """Use FAST_MODEL only when deterministic rules don't match."""
        prompt = (
            "判断用户消息意图并提取参数，严格返回 JSON：\n"
            "action 可选值：\n"
            "- status（查状态/代理/在线）\n"
            "- trigger_news / trigger_papers / trigger_github / trigger_reset（跑预设汇总）\n"
            "- search_github（按用户指定主题实时去 GitHub 搜项目，必须提取简洁英文 query，<=3个OR/AND）\n"
            "- search_arxiv（按用户指定主题实时搜 arXiv 论文，提取英文 query）\n"
            "- search_news（按用户指定主题实时搜近期新闻，提取 query）\n"
            "- web_search（通用联网搜索：实时天气、最新事实/版本/价格/政策、网页资料查询、「帮我搜一下/查一下 xxx」）\n"
            "- deep_read（深度精读/分析缓存里的第 X 篇论文或项目，填 index 从 1 开始）\n"
            "- chat（普通自由对话、常识解释、代码思路、翻译润色、不需要联网查实时信息的问答）\n"
            '格式：{"action":"...","query":"...","index":null,"sort":"stars","days":null,"use_pro":false}\n'
            "如果用户明确要求深度分析/严谨推导/对比论文/用 pro，use_pro 设为 true。\n\n"
            f"用户消息：{user_text}"
        )
        txt = self._chat_completion(
            [{"role": "system", "content": "你是精准的意图路由器，只输出合法 JSON。"}, {"role": "user", "content": prompt}],
            bucket=bucket,
            temperature=0.0,
            max_tokens=220,
        )
        parsed = _extract_json_obj(txt) or {}
        return {
            "action": str(parsed.get("action") or "chat"),
            "query": str(parsed.get("query") or "").strip(),
            "index": parsed.get("index"),
            "sort": str(parsed.get("sort") or "stars"),
            "days": parsed.get("days"),
            "use_pro": bool(parsed.get("use_pro", False)),
        }

    def summarize_search_results(self, kind: str, user_query: str, results: List[Dict[str, Any]], bucket: str = "chat") -> str:
        if not results:
            return f"未检索到与「{user_query}」相关的 {kind} 结果。"
        if kind == "github":
            lines = [
                f"{i+1}. {r['full_name']} | ⭐{r['stars']} | {r['language']} | 更新:{r['pushed_at'][:10]}\n   {r['description'][:180]}\n   {r['url']}"
                for i, r in enumerate(results)
            ]
        elif kind == "arxiv":
            lines = [
                f"{i+1}. [发表时间: {(r.get('published_at') or '')[:10] or '日期未知'}] {r['title']}\n   摘要:{r['summary'][:360]}\n   {r['url']}"
                for i, r in enumerate(results)
            ]
        elif kind == "openreview":
            lines = [
                f"{i+1}. [发表/提交: {r.get('published_at','日期未知')} | {r.get('venue','OpenReview')}] {r['title']}\n   摘要:{r['summary'][:360]}\n   {r['url']}"
                for i, r in enumerate(results)
            ]
        else:
            lines = [
                f"{i+1}. [{(r.get('published_bjt') or (r.get('published_at') or '')[:16])}] {r['title']} ({r.get('source','')})\n   {r['summary'][:200]}\n   {r['url']}"
                for i, r in enumerate(results)
            ]
        extra_note = "每篇论文**必须写明发表时间（`YYYY-MM-DD`）**，并优先突出近 2 年新发表的工作。" if kind in ("arxiv", "openreview") else "每条附上发布时间。"
        prompt = (
            f"用户需求：{user_query}\n请将下面实时检索到的 {kind} 结果整理为清晰的中文编号清单（保留编号 `1, 2, 3...` 方便继续追问，{extra_note} 并附链接与一句话价值点评）：\n\n"
            + "\n\n".join(lines)
        )
        return self._chat_completion(
            [{"role": "system", "content": _build_chat_system_prompt()}, {"role": "user", "content": prompt}],
            bucket=bucket,
            tier="standard",
            max_tokens=1500,
        )

    def deep_analyze_paper(
        self,
        title: str,
        url: str,
        content: str,
        source_mode: str,
        user_question: str = "",
        bucket: str = "chat",
        allow_pro: bool = True,
    ) -> str:
        mode_note = {
            "arxiv_html_in_memory": "已基于 arXiv HTML 全文（纯内存读取，未落盘）分析。",
            "pdf_ram_only": "已基于 arXiv PDF 纯内存文本流（未落盘）分析。",
            "abstract_only": "未获取到全文，当前仅基于摘要分析。",
            "cached_summary": "当前基于当日缓存摘要分析（若提供 arXiv 链接可做全文拆解）。",
        }.get(source_mode, f"内容来源：{source_mode}")
        user_msg = (
            f"论文：{title}\n链接：{url}\n说明：{mode_note}\n"
            + (f"用户额外问题：{user_question}\n" if user_question else "")
            + f"\n--- 论文正文/摘要 ---\n{content[: config.FULLTEXT_MAX_CHARS]}"
        )
        return self._chat_completion(
            [{"role": "system", "content": _build_deep_read_prompt()}, {"role": "user", "content": user_msg}],
            bucket=bucket,
            tier="pro" if allow_pro else "standard",
            temperature=0.2,
            max_tokens=2600,
        )

    def analyze_github_repo(
        self,
        meta: Optional[Dict[str, Any]],
        readme: str,
        user_question: str = "",
        bucket: str = "chat",
        allow_pro: bool = True,
    ) -> str:
        meta_txt = (
            f"仓库: {meta['full_name']} | ⭐{meta['stars']} | 语言: {meta['language']} | 更新: {meta['pushed_at'][:10]}\n"
            f"简介: {meta['description']}\n链接: {meta['url']}"
            if meta
            else "（仓库元数据获取失败，仅基于 README）"
        )
        prompt = (
            f"{meta_txt}\n"
            + (f"用户关注点：{user_question}\n" if user_question else "")
            + f"\n请用中文简洁专业地分析这个项目：核心解决什么问题、技术栈/架构亮点、复现与上手难度、对「{config.RESEARCH_SUMMARY}」的参考价值。\n\n--- README（纯内存读取）---\n{readme[: config.README_MAX_CHARS]}"
        )
        use_pro = allow_pro and bool(user_question and any(k in user_question for k in ("深度", "仔细", "pro", "对比")))
        return self._chat_completion(
            [{"role": "system", "content": _build_chat_system_prompt()}, {"role": "user", "content": prompt}],
            bucket=bucket,
            tier="pro" if use_pro else "standard",
            max_tokens=1800,
        )

    def free_chat(
        self,
        history: List[Dict[str, str]],
        user_text: str,
        context_note: str = "",
        use_pro: bool = False,
        bucket: str = "chat",
    ) -> Tuple[str, str]:
        """General conversation with short in-memory history. Returns (reply, model_used)."""
        sys_content = _build_chat_system_prompt()
        if context_note:
            sys_content += f"\n\n[当前会话可参考的最新内存缓存上下文]\n{context_note[:6000]}"
        msgs: List[Dict[str, str]] = [{"role": "system", "content": sys_content}]
        for turn in history[-config.CHAT_MAX_TURNS * 2 :]:
            msgs.append({"role": turn["role"], "content": turn["content"][:2000]})
        msgs.append({"role": "user", "content": user_text})
        resolved_tier = "pro" if use_pro else "standard"
        reply = self._chat_completion(
            msgs,
            bucket=bucket,
            tier=resolved_tier,
            temperature=0.35 if not use_pro else 0.2,
            max_tokens=2000,
        )
        return reply, (config.PRO_MODEL if use_pro else config.STANDARD_MODEL)

    def web_search_answer(
        self,
        user_query: str,
        search_query: str = "",
        bucket: str = "chat",
        history: Optional[List[Dict[str, str]]] = None,
    ) -> str:
        """General real-time web search using OpenAI Responses web_search, falling back to DuckDuckGo HTML."""
        api_key = get_secret("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY 未配置，请先运行 setup_secrets.py")

        q = (search_query or user_query).strip()
        if config.WEB_SEARCH_PROVIDER != "duckduckgo":
            self._check_and_reserve(bucket=bucket, use_pro=False)
            model = config.STANDARD_MODEL if bucket == "chat" else config.FAST_MODEL
            # Build concise prompt with current Beijing time and short context
            ctx = ""
            if history:
                recent = history[-4:]
                ctx = "最近对话：\n" + "\n".join(f"{t['role']}: {t['content'][:300]}" for t in recent) + "\n\n"
            inp = (
                f"当前北京时间：{_now_bjt_label()}。\n"
                f"{ctx}请联网检索并简洁准确地用中文 Markdown 回答以下问题，文末附上主要参考链接：\n{user_query}"
            )
            try:
                r = overseas_session.post(
                    f"{config.OPENAI_BASE_URL}/responses",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json={
                        "model": model,
                        "tools": [{"type": "web_search"}],
                        "input": inp,
                    },
                    timeout=config.LLM_TIMEOUT,
                )
                if r.status_code == 200:
                    data = r.json()
                    txt = (data.get("output_text") or "").strip()
                    if not txt:
                        parts: List[str] = []
                        urls: List[str] = []
                        for out in data.get("output") or []:
                            for c in out.get("content") or []:
                                if c.get("type") == "output_text":
                                    parts.append(c.get("text") or "")
                                    for ann in c.get("annotations") or []:
                                        if ann.get("type") == "url_citation" and ann.get("url"):
                                            u = ann["url"]
                                            t = ann.get("title") or u
                                            link = f"[{t}]({u})"
                                            if link not in urls:
                                                urls.append(link)
                        txt = "".join(parts).strip()
                        if urls and "http" not in txt:
                            txt += "\n\n**参考来源**：" + " | ".join(urls[:5])
                    if txt:
                        return txt
                else:
                    EVENTS.warn("web_search", f"Responses API HTTP {r.status_code}, falling back to DDG")
            except Exception as e:
                EVENTS.warn("web_search", f"Responses API err ({type(e).__name__}), falling back to DDG")

        # Fallback: free DuckDuckGo HTML search + LLM synthesis
        hits = ddg_search.search_duckduckgo(q, max_results=6)
        if not hits:
            return f"暂未联网检索到「{q}」的可靠结果，请换个关键词重试。"
        lines = [f"{i+1}. {h['title']}\n   {h['snippet']}\n   {h['url']}" for i, h in enumerate(hits)]
        prompt = (
            f"当前北京时间：{_now_bjt_label()}。\n用户问题：{user_query}\n"
            "请基于以下 DuckDuckGo 实时搜索结果用中文简洁回答，并保留关键来源链接（不要编造结果里没有的信息）：\n\n"
            + "\n\n".join(lines)
        )
        return self._chat_completion(
            [{"role": "system", "content": _build_chat_system_prompt()}, {"role": "user", "content": prompt}],
            bucket=bucket,
            tier="standard" if bucket == "chat" else "fast",
            max_tokens=1400,
        )

    # --- v4 Features: Multi-Paper Comparison, Peer Review, Webpage/YT Summary, Weekly Digest, NL Reminder Parser ---
    def compare_papers(
        self,
        paper_docs: List[Dict[str, str]],
        user_question: str = "",
        bucket: str = "chat",
        allow_pro: bool = True,
    ) -> str:
        blocks = []
        for i, p in enumerate(paper_docs[:4], 1):
            blocks.append(
                f"### 论文 {i}: {p['title']}\n"
                f"- 发表时间: {p.get('pub_date', '日期未知')} | 链接: {p['url']}\n"
                f"- 正文/摘要:\n{p['content'][:12000]}"
            )
        prompt = (
            "请对以下论文做**顶会审稿级横向对比**（中文 Markdown）：\n"
            "1. 先给一张清晰的 **Markdown 对比表格**（维度：发表时间、核心问题、输入模态/表征、关键方法/损失、仿真器或实验基准、开源情况、主要优缺点）；\n"
            "2. 深入剖析它们之间的**本质技术差异、演进脉络与互补性**；\n"
            f"3. 结合用户课题「{config.RESEARCH_SUMMARY}」，给出选型与融合建议。\n"
            + (f"用户额外追问：{user_question}\n" if user_question else "")
            + "\n\n" + "\n\n".join(blocks)
        )
        return self._chat_completion(
            [{"role": "system", "content": _build_chat_system_prompt()}, {"role": "user", "content": prompt}],
            bucket=bucket,
            tier="pro" if allow_pro else "standard",
            temperature=0.2,
            max_tokens=2600,
        )

    def peer_review_draft(self, draft_text: str, bucket: str = "chat", allow_pro: bool = True) -> str:
        prompt = (
            "你是一位严格且有建设性的顶会（CVPR/ICCV/RSS/CoRL/NeurIPS）资深 Area Chair + 审稿人。\n"
            "请对用户提交的论文草稿（Abstract / Method / Intro 片段）进行模拟审稿（中文 Markdown）：\n"
            "1. **Summary（一句话概括）**\n"
            "2. **Strengths（亮点，2–3 条）**\n"
            "3. **Weaknesses & 逻辑漏洞（尖锐但具体，3–5 条）**\n"
            "4. **预判 Rebuttal 必考问题（3 个审稿人最可能追问的问题 + 建议回应思路）**\n"
            "5. **可落地修改建议与评分预估（1–10 分）**\n\n"
            f"--- 待审草稿 ---\n{draft_text[:14000]}"
        )
        return self._chat_completion(
            [{"role": "system", "content": _build_chat_system_prompt()}, {"role": "user", "content": prompt}],
            bucket=bucket,
            tier="pro" if allow_pro else "standard",
            temperature=0.2,
            max_tokens=2200,
        )

    def summarize_web_content(
        self,
        kind: str,
        title: str,
        url: str,
        content: str,
        user_question: str = "",
        bucket: str = "chat",
    ) -> str:
        label = "YouTube 视频字幕" if kind == "youtube" else "网页/技术博客正文"
        ts_hint = "请按主题分段总结要点，并在关键观点旁保留原视频 `[MM:SS]` 时间戳。" if kind == "youtube" else "请提炼核心结论、技术细节、亮点与局限。"
        prompt = (
            f"内容类型：{label}（纯内存读取，未落盘）\n标题：{title}\n链接：{url}\n"
            + (f"用户关注点：{user_question}\n" if user_question else "")
            + f"{ts_hint}\n\n--- 原文内容 ---\n{content[: config.WEB_READER_MAX_CHARS]}"
        )
        return self._chat_completion(
            [{"role": "system", "content": _build_chat_system_prompt()}, {"role": "user", "content": prompt}],
            bucket=bucket,
            tier="standard" if bucket == "chat" else "fast",
            max_tokens=1800,
        )

    def summarize_weekly_digest(self, highlights: List[Dict[str, Any]]) -> str:
        lines = [
            f"- [{h.get('kind','')}] (score={h.get('score',0)}) {h.get('title','')} | {h.get('url','')}"
            for h in highlights[:40]
        ]
        prompt = (
            "请基于过去 7 天收集到的高价值热点、论文与开源项目，撰写一份 **KunResearch 每周趋势综述**（中文 Markdown，控制在 2000 字内）：\n"
            "1. **本周 3 大核心技术风向**（提炼跨事件/跨论文的共同趋势，不要只做流水账）\n"
            f"2. **本周必读 Top 3 论文**（结合「{config.RESEARCH_SUMMARY}」说明为何值得精读，附链接）\n"
            "3. **本周最值得关注的开源项目 / 工具更新**（附链接）\n"
            "4. **下周关注建议**（1–2 句）\n\n"
            "--- 本周高光素材 ---\n" + "\n".join(lines)
        )
        return self._chat_completion(
            [{"role": "system", "content": _build_chat_system_prompt()}, {"role": "user", "content": prompt}],
            bucket="report",
            tier="standard",
            max_tokens=2000,
        )

    def parse_reminder_nl(self, user_text: str, now_bjt: datetime, bucket: str = "chat") -> Optional[Dict[str, Any]]:
        """Parse natural language reminder into due_iso (UTC+8) and reminder text."""
        now_s = now_bjt.strftime("%Y-%m-%d %H:%M:%S")
        wd = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")[now_bjt.weekday()]
        prompt = (
            f"当前北京时间：{now_s}（{wd}，UTC+8）。\n"
            "把用户的提醒请求解析为严格 JSON（北京时间）：\n"
            '{"ok": true/false, "due_bjt": "YYYY-MM-DD HH:MM", "text": "提醒事项内容(<=80字)"}\n'
            "如果无法确定明确时间，设 ok=false。\n\n"
            f"用户消息：{user_text}"
        )
        txt = self._chat_completion(
            [{"role": "system", "content": "你是精准的中文时间解析器，只输出合法 JSON。"}, {"role": "user", "content": prompt}],
            bucket=bucket,
            tier="fast",
            temperature=0.0,
            max_tokens=180,
        )
        parsed = _extract_json_obj(txt) or {}
        if not parsed.get("ok") or not parsed.get("due_bjt"):
            return None
        try:
            dt = datetime.strptime(str(parsed["due_bjt"]).strip()[:16], "%Y-%m-%d %H:%M").replace(tzinfo=config.TZ_CN)
            return {"due_ts": dt.timestamp(), "due_bjt": dt.strftime("%Y-%m-%d %H:%M"), "text": str(parsed.get("text") or user_text).strip()[:160]}
        except ValueError:
            return None

    def extract_preference_terms(self, title: str, summary: str = "") -> List[str]:
        """Extract 2-4 concise topic keywords from an item for feedback preference tuning."""
        prompt = (
            "从下面标题/摘要中提取 2–4 个最核心的英文或中文技术主题词（短词，不要泛词如 AI/model/paper），返回 JSON：\n"
            '{"terms": ["term1", "term2"]}\n\n'
            f"标题: {title}\n摘要: {summary[:300]}"
        )
        txt = self._chat_completion(
            [{"role": "system", "content": "你是关键词提取器，只输出合法 JSON。"}, {"role": "user", "content": prompt}],
            bucket="chat",
            tier="fast",
            temperature=0.0,
            max_tokens=120,
        )
        parsed = _extract_json_obj(txt) or {}
        terms = parsed.get("terms") or []
        return [str(t).strip() for t in terms if str(t).strip()][:4]
