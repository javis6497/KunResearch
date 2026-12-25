# -*- coding: utf-8 -*-
"""KunResearch central configuration.

Loads user-specific research topics, keywords, queries, proxy, and model IDs
from local gitignored `profile.json` (falling back to `profile.example.json`).
"""
from __future__ import annotations

import json
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any, Dict

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state.json"
DPAPI_SECRET_FILE = BASE_DIR / ".secrets.dpapi"
PROFILE_FILE = BASE_DIR / "profile.json"
PROFILE_EXAMPLE_FILE = BASE_DIR / "profile.example.json"

TZ_CN = timezone(timedelta(hours=8))


def _load_profile() -> Dict[str, Any]:
    for candidate in (PROFILE_FILE, PROFILE_EXAMPLE_FILE):
        if candidate.exists():
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
    return {}


_PROFILE = _load_profile()
_MODELS = _PROFILE.get("models") or {}
_RESEARCH = _PROFILE.get("research") or {}
_KEYWORDS = _PROFILE.get("keywords") or {}
_QUERIES = _PROFILE.get("queries") or {}
_GROUP = _PROFILE.get("group_chat") or {}
_WEB_SEARCH = _PROFILE.get("web_search") or {}
_NOTIFIERS = _PROFILE.get("notifiers") or {}
_WATCHES = _PROFILE.get("watches") or {}
_WEEKLY = _PROFILE.get("weekly_report") or {}

ACTIVE_PROFILE_NAME = PROFILE_FILE.name if PROFILE_FILE.exists() else PROFILE_EXAMPLE_FILE.name
ASSISTANT_NAME = str(_PROFILE.get("assistant_name") or "KunResearch")

# --- Network & Proxy ---
USE_PROXY = bool(_PROFILE.get("use_proxy", True))
PROXY_URL = str(_PROFILE.get("proxy_url") or "http://127.0.0.1:7897") if USE_PROXY else ""
PROXY_FALLBACK_URL = str(_PROFILE.get("proxy_fallback_url") or "socks5h://127.0.0.1:7897") if USE_PROXY else ""
USER_AGENT = f"{ASSISTANT_NAME}/3.0 (personal-research-assistant; local)"
HTTP_TIMEOUT = 20

# --- OpenAI Models (3-tier routing: fast / standard / pro) ---
OPENAI_BASE_URL = str(_PROFILE.get("openai_base_url") or "https://api.openai.com/v1")
FAST_MODEL = str(_MODELS.get("fast") or "gpt-4o-mini")
STANDARD_MODEL = str(_MODELS.get("standard") or _MODELS.get("fast") or "gpt-4o")
PRO_MODEL = str(_MODELS.get("pro") or "gpt-4o")
LLM_TIMEOUT = 60
PRO_LLM_TIMEOUT = 150

# --- Isolated Daily LLM Quotas (reset at Beijing 00:00) ---
REPORT_FAST_LIMIT = 20       # Reserved for Track B scheduled digests
ALERT_FAST_LIMIT = 45        # Track A P0/P1 scoring & checks
CHAT_FAST_LIMIT = 40         # Free chat & on-demand live search
RESET_LLM_DAILY_LIMIT = 15   # Dedicated cap for reset preview verification
DAILY_PRO_LIMIT = 8          # Deep paper analysis / comparison / explicit pro

# --- Track A Polling Intervals (seconds) ---
CODEX_MCP_POLL_INTERVAL = 3 * 60       # 3 min lightweight poll on codex-resets.com/mcp (@thsottiaux)
RESET_POLL_INTERVAL = 12 * 60          # 12 min full reset poll (RSS + HN)
NEWS_POLL_INTERVAL = 25 * 60           # 25 min
GITHUB_POLL_INTERVAL = 150 * 60        # 2.5 hr
HF_PAPERS_POLL_INTERVAL = 90 * 60      # 1.5 hr
ARXIV_WINDOW_POLL_INTERVAL = 25 * 60   # Mon-Fri 08:45-11:15 BJT
ARXIV_DAY_POLL_INTERVAL = 180 * 60     # Other daytime hours (07:00-22:59 BJT)
ARXIV_MIN_REQUEST_GAP = 3.2            # Strict >= 3s per arXiv API rules

# --- Track A Alert Thresholds & Guardrails ---
NEWS_ALERT_THRESHOLD = 8.5
GITHUB_ALERT_THRESHOLD = 8.0
PAPER_ALERT_THRESHOLD = 9.0

GITHUB_VIRAL_HOURS = 72
GITHUB_VIRAL_STARS = 150
GITHUB_SPIKE_DELTA = 80
GITHUB_SPIKE_RATE_PER_HR = 12.0
GITHUB_TOPIC_MIN_STARS = 35
GITHUB_MIN_REQUEST_GAP = 3.2

MAX_DAILY_P1_ALERTS = 8
P1_MIN_INTERVAL_SECONDS = 15 * 60

QUIET_HOURS = ("01:00", "07:30")
QUIET_HOURS_ENABLED_DEFAULT = False
QUIET_HOURS_ALLOW_P0 = True

# --- Track B Scheduled Reports (Beijing Time HH:MM) ---
AI_REPORT_TIME = "09:30"
AI_REPORT_RETRY_TIME = "10:15"
PAPER_REPORT_TIME = "10:00"
PAPER_REPORT_RETRY_TIME = "11:15"
GITHUB_REPORT_TIME = "10:30"
GITHUB_REPORT_RETRY_TIME = "11:30"
GITHUB_REPORT_INTERVAL_DAYS = 3
SCHEDULER_TICK_SECONDS = 30
MAX_DAILY_TASK_RETRIES = 2
# --- Freshness Constraints ---
NEWS_MAX_AGE_HOURS = 24      # Strictly drop AI news older than 24 hours
PAPER_MAX_AGE_DAYS = 730     # Prioritize papers published within the last 2 years (730 days)
PAPER_DAILY_TARGET = 5

# --- In-memory Full-Text Analysis Caps (ZERO disk persistence) ---
FULLTEXT_MAX_CHARS = 36000
PDF_MAX_BYTES = 18 * 1024 * 1024
README_MAX_CHARS = 18000
CHAT_MAX_TURNS = 10

# --- State File TTL & Size Control ---
SEEN_TTL_DAYS = 14
SEEN_MAX_ENTRIES = 600
REPO_SNAPSHOT_TTL_DAYS = 21
REPO_SNAPSHOT_MAX_ENTRIES = 250
MEMORY_EVENT_LIMIT = 20

# --- DingTalk Messaging & Group Guest Controls ---
DINGTALK_MAX_CHARS = 3800
DINGTALK_API_BASE = "https://api.dingtalk.com"
GROUP_CHAT_ALLOW_GUESTS = bool(_GROUP.get("allow_guests", False))
GROUP_ALLOWED_CONVERSATION_IDS = list(_GROUP.get("allowed_conversation_ids") or [])
GROUP_GUEST_DAILY_LIMIT = int(_GROUP.get("guest_daily_limit", 30))
GROUP_GUEST_ALLOW_PRO = bool(_GROUP.get("guest_allow_pro", False))

# --- General Web Search ---
WEB_SEARCH_ENABLED = bool(_WEB_SEARCH.get("enabled", True))
WEB_SEARCH_PROVIDER = str(_WEB_SEARCH.get("provider") or "openai").lower()  # "openai" (DDG fallback) | "duckduckgo"
WEB_READER_MAX_CHARS = 28000

# --- Pluggable Notifiers ---
ENABLED_NOTIFIERS = list(_NOTIFIERS.get("enabled") or ["dingtalk"])

# --- Scholar / Repo / Code / Conference Watches ---
WATCHED_PAPERS = list(_WATCHES.get("papers") or [])
WATCHED_AUTHORS = list(_WATCHES.get("authors") or [])
WATCHED_REPOS = list(_WATCHES.get("repos") or [])
WATCHED_CONFERENCES = list(_WATCHES.get("conferences") or ["CVPR", "ICCV", "NeurIPS", "ICLR", "ICML"])
SCHOLAR_POLL_INTERVAL = 6 * 3600       # 6 hours (citations + authors)
REPO_WATCH_POLL_INTERVAL = 4 * 3600    # 4 hours (releases + code-watch)
DDL_CHECK_INTERVAL = 12 * 3600         # 12 hours (30d / 7d / 1d conference DDL alerts)
DDL_REMIND_DAYS = (30, 7, 1)

# --- Weekly Digest (Sunday 20:00 BJT by default; weekday 0=Mon .. 6=Sun) ---
WEEKLY_REPORT_ENABLED = bool(_WEEKLY.get("enabled", True))
WEEKLY_REPORT_WEEKDAY = int(_WEEKLY.get("weekday", 6))
WEEKLY_REPORT_TIME = str(_WEEKLY.get("time") or "20:00")

# --- User-Customizable Research Profile ---
NEWS_SECTION_2_TITLE = str(_PROFILE.get("news_section_2_title") or "垂直领域重点进展")
RESEARCH_SUMMARY = str(_RESEARCH.get("summary") or "大语言模型、多模态理解、AI Agent 与高效推理")
RESEARCH_BASELINES = list(_RESEARCH.get("baselines") or ["领域经典代表工作", "近期高星开源基线"])
RESEARCH_TAKEAWAY_POINTS = list(_RESEARCH.get("takeaway_points") or ["问题建模与数据构建", "可迁移模块", "开源与复现成本"])
PRO_TRIGGER_KEYWORDS = tuple(
    str(k).lower() for k in (_RESEARCH.get("pro_trigger_keywords") or ["深度分析", "深度精读", "审稿", "公式推导", "详细对比", "用 pro", "用pro"])
)

# --- Domain Keywords & Compliant GitHub Queries (<=5 ops, <=256 chars) ---
S_TIER_KEYWORDS = list(_KEYWORDS.get("s_tier") or ["llm agent", "reasoning", "multimodal"])
A_TIER_KEYWORDS = list(_KEYWORDS.get("a_tier") or ["transformer", "rag", "alignment"])
AI_BRAND_KEYWORDS = list(_KEYWORDS.get("ai_brands") or ["openai", "gemini", "claude", "anthropic", "deepseek", "qwen"])
AI_BURST_KEYWORDS = list(_KEYWORDS.get("ai_burst") or ["release", "launch", "open-source", "sota", "benchmark", "发布", "开源", "上线"])

GITHUB_HOT_QUERIES_NEW = list(_QUERIES.get("github_hot_new") or ["ai OR llm OR agent"])
GITHUB_HOT_QUERIES_ACTIVE_OLD = list(_QUERIES.get("github_hot_active_old") or ["agent OR inference OR eval"])
GITHUB_TOPIC_KEYWORDS = list(_KEYWORDS.get("github_topic") or ["agent", "llm", "rag", "mcp"])

RESET_RSS_QUERIES = list(_QUERIES.get("reset_rss") or [
    '"codex" (reset OR quota OR limit) when:1d',
    '("Gemini CLI" OR "Gemini") (quota OR reset OR limit) when:1d',
    '("Claude" OR "Claude Code") ("usage limit" OR reset OR quota) when:1d',
    '"codex-resets" when:2d',
])

NEWS_RSS_QUERIES = list(_QUERIES.get("news_rss") or [
    "OpenAI OR Gemini OR Anthropic OR Claude when:1d",
    "DeepSeek OR Kimi OR MiniMax OR Qwen when:1d",
])

ARXIV_QUERIES = list(_QUERIES.get("arxiv") or [
    '(all:"LLM agent" OR all:"reasoning" OR all:"multimodal")',
])
