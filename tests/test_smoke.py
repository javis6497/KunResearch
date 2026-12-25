# -*- coding: utf-8 -*-
"""Offline unit tests for KunResearch v3 (no live API or secret required)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
from alert_engine import AlertEngine
from dingtalk_bot import split_markdown
from main import acquire_single_instance_mutex
from scheduler import is_github_report_due
from sources import github_hot, news, papers, resets
from state_store import StateStore, make_fingerprint


class TestKunResearchSmoke(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "state.json"
        self.state = StateStore(self.state_path)
        self.sent_msgs: list[str] = []
        self.llm = MagicMock()
        self.engine = AlertEngine(
            state=self.state,
            llm=self.llm,
            sender=lambda msg: (self.sent_msgs.append(msg) or True),
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_github_queries_compliant(self) -> None:
        for q in config.GITHUB_HOT_QUERIES_NEW:
            full = f"({q}) created:>=2026-12-20"
            ok, reason = github_hot.validate_github_query(full)
            self.assertTrue(ok, f"Bad new query: {full} -> {reason}")
        for q in config.GITHUB_HOT_QUERIES_ACTIVE_OLD:
            full = f"({q}) pushed:>=2026-12-09 created:<2026-11-23"
            ok, reason = github_hot.validate_github_query(full)
            self.assertTrue(ok, f"Bad active-old query: {full} -> {reason}")
        # Reject non-compliant queries
        bad_ops = "a OR b OR c OR d OR e OR f OR g"
        self.assertFalse(github_hot.validate_github_query(bad_ops)[0])
        self.assertFalse(github_hot.validate_github_query("x" * 260)[0])

    def test_reset_baseline_no_spam_and_p0_bypasses_p1_cap(self) -> None:
        # Fill P1 daily cap to 8/8
        for _ in range(config.MAX_DAILY_P1_ALERTS):
            self.state.record_p1_push(1, now_ts=1000.0)

        payload_1 = {
            "backend": "mcp",
            "items": [
                {
                    "id": "1001",
                    "fp": make_fingerprint("reset:codex:1001"),
                    "product": "Codex",
                    "title": "Back to 100%",
                    "summary": "Reset done",
                    "url": "https://x.com/thsottiaux/status/1001",
                    "published_at": "2026-12-19T22:21:11Z",
                    "source_name": "codex-resets.com/mcp",
                    "source_tier": "tracked_official",
                    "raw_type": "regular",
                }
            ],
        }
        # First run ONLY establishes baseline
        res0 = self.engine.check_resets(payload=payload_1)
        self.assertEqual(res0, [])
        self.assertEqual(len(self.sent_msgs), 0)
        self.assertTrue(self.state.is_baseline_initialized("resets_initialized"))

        # Completed-only reset MUST be suppressed; ONLY upcoming previews (scheduled / watch / "tomorrow we reset") trigger P0!
        self.llm.judge_reset_event.side_effect = [
            {"is_upcoming_reset": True, "product": "Codex", "source_type": "官方计划/预告", "eta": "2026-12-24 10:00", "summary": "Codex 明天将重置", "confidence": 0.99},
            {"is_upcoming_reset": True, "product": "Gemini", "source_type": "社区/聚合线索", "eta": "", "summary": "Gemini CLI 即将重置", "confidence": 0.88},
            {"is_upcoming_reset": True, "product": "Claude", "source_type": "社区/聚合线索", "eta": "", "summary": "Claude Code 计划重置", "confidence": 0.9},
        ]
        payload_2 = {
            "backend": "mcp",
            "items": payload_1["items"] + [
                # Completed-only reset -> NO upcoming hint -> MUST NOT alert or call LLM!
                {"id": "done1", "fp": make_fingerprint("reset:codex:done1"), "product": "Codex", "title": "Reset landed", "summary": "Back to 100%. Enjoy!", "url": "https://x.com/t/done1", "source_name": "mcp", "source_tier": "tracked_official", "raw_type": "regular"},
                # Upcoming previews -> MUST trigger P0 even when P1 cap is full!
                {"id": "sched1", "fp": make_fingerprint("reset:codex:sched1"), "product": "Codex", "title": "Scheduled reset tomorrow", "summary": "Tomorrow, we reset again", "url": "https://x.com/t/sched1", "source_name": "mcp", "source_tier": "tracked_official", "raw_type": "scheduled", "is_upcoming_hint": True},
                {"id": "g1", "fp": make_fingerprint("reset:gemini:g1"), "product": "Gemini", "title": "Gemini quota will reset tomorrow", "summary": "upcoming reset", "url": "https://example.com/g1", "source_name": "RSS", "source_tier": "community_rss", "raw_type": "rss"},
                {"id": "c1", "fp": make_fingerprint("reset:claude:c1"), "product": "Claude", "title": "Claude Code scheduled usage limit reset soon", "summary": "upcoming", "url": "https://example.com/c1", "source_name": "RSS", "source_tier": "community_rss", "raw_type": "rss"},
            ],
        }
        res1 = self.engine.check_resets(payload=payload_2)
        self.assertEqual(len(res1), 3)
        self.assertEqual(len(self.sent_msgs), 3)
        self.assertIn("P0 额度重置预告", self.sent_msgs[0])
        self.assertIn("Gemini", self.sent_msgs[1])
        self.assertIn("Claude", self.sent_msgs[2])
        self.assertTrue(all("done1" not in m for m in self.sent_msgs))

    def test_p1_merge_cooldown_daily_cap_and_dedup(self) -> None:
        now = datetime.now(config.TZ_CN)
        t0 = now.timestamp()

        # Batch of 2 P1 hits merges into 1 message
        self.llm.score_news_item.return_value = {"score": 9.1, "why_now": "重大发布", "bullets": ["亮点A", "亮点B"]}
        candidates = [
            {"fp": make_fingerprint("n1"), "title": "OpenAI launches GPT-Next open-source weights", "summary": "SOTA release", "source": "OpenAI", "url": "https://example.com/n1", "published_at": now.isoformat()},
            {"fp": make_fingerprint("n2"), "title": "DeepSeek announces new API pricing breakthrough", "summary": "release weights", "source": "TechCrunch", "url": "https://example.com/n2", "published_at": now.isoformat()},
        ]
        r1 = self.engine.check_ai_news_alerts(candidates=candidates)
        self.assertTrue(r1["sent"])
        self.assertEqual(r1["count"], 2)
        self.assertEqual(len(self.sent_msgs), 1)
        # Marked alerted -> Track B daily digest will skip / footnote these!
        self.assertTrue(self.state.is_alerted(candidates[0]["fp"]))
        self.assertTrue(self.state.is_alerted(candidates[1]["fp"]))
        last_ts = float(self.state.get_counters(now)["last_p1_ts"])

        # Cooldown check (< 15 min)
        gh_alert = [{"fp": make_fingerprint("gh1"), "kind": "github", "badge": "GitHub 爆发飙升", "title": "org/mano-retarget", "score": 8.7, "reason": "飙升", "summary": "demo", "url": "https://github.com/org/mano-retarget"}]
        r2 = self.engine.emit_p1_batch(gh_alert, now_ts=last_ts + 60, now=now)
        self.assertFalse(r2["sent"])
        self.assertEqual(r2["reason"], "cooldown_deferred")

        # After cooldown expires, flush sends it
        r3 = self.engine.flush_deferred_p1(now_ts=last_ts + config.P1_MIN_INTERVAL_SECONDS + 10, now=now)
        self.assertTrue(r3["sent"])
        self.assertEqual(r3["count"], 1)

        # Daily cap check (already 3 sent, push 6 more -> only 5 sent to hit 8)
        extra = [
            {"fp": make_fingerprint(f"p{i}"), "kind": "paper", "badge": "S 级高契合论文", "title": f"Paper {i}", "score": 9.3, "reason": "S级", "summary": "s", "url": f"https://arxiv.org/abs/2612.0000{i}"}
            for i in range(6)
        ]
        r4 = self.engine.emit_p1_batch(extra, now_ts=last_ts + 2 * config.P1_MIN_INTERVAL_SECONDS + 20, now=now)
        self.assertTrue(r4["sent"])
        self.assertEqual(r4["count"], 5)
        self.assertEqual(self.state.get_counters(now)["p1_alerts"], config.MAX_DAILY_P1_ALERTS)

        # Next attempt blocked by daily cap
        r5 = self.engine.emit_p1_batch([{"fp": make_fingerprint("over"), "kind": "news", "badge": "x", "title": "Over", "score": 9.5, "reason": "x", "summary": "x", "url": "https://example.com/over"}], now_ts=last_ts + 99999, now=now)
        self.assertFalse(r5["sent"])
        self.assertEqual(r5["reason"], "daily_cap")

    def test_persisted_toggles_and_3day_github_cycle(self) -> None:
        self.state.set_toggle("alerts_paused", True)
        self.state.set_toggle("quiet_hours_enabled", True)
        self.state.set_last_run_date("last_github_report_date", "2026-12-21")

        # Reload fresh StateStore instance (simulates process restart)
        reloaded = StateStore(self.state_path)
        self.assertTrue(reloaded.get_toggle("alerts_paused"))
        self.assertTrue(reloaded.get_toggle("quiet_hours_enabled"))
        self.assertFalse(is_github_report_due(reloaded.get_last_run_date("last_github_report_date"), "2026-12-23", 3))
        self.assertTrue(is_github_report_due(reloaded.get_last_run_date("last_github_report_date"), "2026-12-24", 3))

    def test_split_markdown_chunks(self) -> None:
        long_text = "\n\n".join(f"Paragraph {i}: " + ("内容" * 400) for i in range(10))
        chunks = split_markdown(long_text, max_chars=3800)
        self.assertGreater(len(chunks), 1)
        for ch in chunks:
            self.assertLessEqual(len(ch), 3800)

    def test_state_ttl_pruning(self) -> None:
        now_ts = 1_800_000_000.0
        old_ts = now_ts - (config.SEEN_TTL_DAYS + 2) * 86400
        self.state.mark_seen("old_fp", "news", "old", alerted=False, now_ts=old_ts)
        self.state.mark_seen("new_fp", "news", "new", alerted=False, now_ts=now_ts)
        self.state.update_repo_snapshot("r_old", 10, now_ts=now_ts - (config.REPO_SNAPSHOT_TTL_DAYS + 2) * 86400)
        self.state.update_repo_snapshot("r_new", 99, now_ts=now_ts)
        removed = self.state.prune(now_ts=now_ts)
        self.assertGreaterEqual(removed, 2)
        self.assertFalse(self.state.is_seen("old_fp"))
        self.assertTrue(self.state.is_seen("new_fp"))
        self.assertIsNone(self.state.get_repo_snapshot("r_old"))
        self.assertEqual(self.state.get_repo_snapshot("r_new")[0], 99)

    def test_single_instance_mutex(self) -> None:
        name = f"Local\\KunResearch_TestMutex_{os.getpid()}"
        h1, exists1 = acquire_single_instance_mutex(name)
        self.assertIsNotNone(h1)
        self.assertFalse(exists1)
        h2, exists2 = acquire_single_instance_mutex(name)
        self.assertIsNone(h2)
        self.assertTrue(exists2)
        import ctypes
        ctypes.windll.kernel32.CloseHandle(h1)

    def test_no_log_or_pdf_in_project_dir(self) -> None:
        root = config.BASE_DIR
        bad_files = list(root.glob("*.log")) + list(root.glob("*.pdf"))
        self.assertEqual(bad_files, [])

    def test_group_chat_long_reply_stays_in_group_and_auth(self) -> None:
        import asyncio
        from unittest.mock import patch
        from dingtalk_bot import KunResearchChatbotHandler

        router = MagicMock()
        long_reply = "\n\n".join(f"Section {i}: " + ("字" * 500) for i in range(10))
        router.handle_message.return_value = long_reply
        sender = MagicMock()
        handler = KunResearchChatbotHandler(router, allowed_user_id="USER_OK", sender=sender)

        posted = []

        def fake_post(url, json=None, timeout=15):
            posted.append((url, json))
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"errcode": 0}
            return resp

        cb_ok = MagicMock()
        cb_ok.data = {
            "conversationType": "2",
            "senderStaffId": "USER_OK",
            "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=abc",
            "msgtype": "text",
            "text": {"content": "深度精读"},
        }
        cb_bad = MagicMock()
        cb_bad.data = {
            "conversationType": "1",  # DM from stranger MUST be ignored
            "senderStaffId": "STRANGER",
            "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=abc",
            "msgtype": "text",
            "text": {"content": "hi"},
        }
        cb_guest_group = MagicMock()
        cb_guest_group.data = {
            "conversationType": "2",
            "openConversationId": "cid_group_1",
            "senderStaffId": "GUEST_1",
            "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=abc",
            "msgtype": "text",
            "text": {"content": "你好"},
        }
        with patch("dingtalk_bot.direct_session.post", side_effect=fake_post), \
             patch.object(config, "GROUP_CHAT_ALLOW_GUESTS", True):
            status_bad, reason_bad = asyncio.run(handler.process(cb_bad))
            self.assertEqual(reason_bad, "ignored")
            self.assertEqual(len(posted), 0)

            status_ok, reason_ok = asyncio.run(handler.process(cb_ok))
            self.assertEqual(reason_ok, "OK")
            self.assertGreater(len(posted), 1)
            self.assertEqual(posted[0][1].get("at"), {"atUserIds": ["USER_OK"]})
            self.assertNotIn("at", posted[1][1])
            sender.send_markdown.assert_not_called()

            # Group guest allowed when enabled, passed is_admin=False and isolated session key
            prev_len = len(posted)
            status_g, reason_g = asyncio.run(handler.process(cb_guest_group))
            self.assertEqual(reason_g, "OK")
            self.assertGreater(len(posted), prev_len)
            args, _ = router.handle_message.call_args
            self.assertFalse(args[1])  # is_admin == False
            self.assertIn("GUEST_1", args[2])  # isolated session_key

    def test_guest_permission_restrictions_and_session_isolation(self) -> None:
        from dingtalk_bot import ConversationRouter

        llm = MagicMock()
        llm.classify_intent.return_value = {"action": "chat", "query": "", "use_pro": True}
        llm.free_chat.return_value = ("hi", config.STANDARD_MODEL)
        router = ConversationRouter(
            state=self.state,
            llm=llm,
            sender=MagicMock(),
            memory_cache={},
            report_runners={"ai": lambda m: "ai", "papers": lambda m: "p", "github": lambda m: "g"},
            poll_timestamps_fn=lambda: {},
        )
        # Guest blocked from toggles and status
        r_toggle = router.handle_message("暂停即时速报", is_admin=False, session_key="group:c1:g1")
        self.assertIn("管理员", r_toggle)
        self.assertFalse(self.state.get_toggle("alerts_paused"))

        r_status = router.handle_message("状态", is_admin=False, session_key="group:c1:g1")
        self.assertNotIn("state.json", r_status)

        # Guest chat uses guest_chat bucket and cannot auto-upgrade to PRO when GROUP_GUEST_ALLOW_PRO=False
        router.handle_message("详细对比一下", is_admin=False, session_key="group:c1:g1")
        _, kwargs = llm.free_chat.call_args
        self.assertEqual(kwargs["bucket"], "guest_chat")
        self.assertFalse(kwargs["use_pro"])

        # Clearing guest history does not clear admin DM history
        router._add_turn("dm", "owner q", "owner a")
        router.clear_history("group:c1:g1")
        self.assertEqual(len(router._get_history("dm")), 2)
        self.assertEqual(len(router._get_history("group:c1:g1")), 0)

    def test_news_strict_24h_filter(self) -> None:
        from datetime import timezone
        now = datetime(2026, 12, 23, 14, 0, tzinfo=timezone.utc)
        fresh = {"title": "fresh", "published_at": (now - timedelta(hours=6)).isoformat()}
        borderline = {"title": "25h old", "published_at": (now - timedelta(hours=25)).isoformat()}
        week_old = {"title": "7d old", "published_at": (now - timedelta(days=7)).isoformat()}
        undated = {"title": "no date", "published_at": ""}
        self.assertTrue(news.is_within_hours(fresh, max_hours=24, now=now))
        self.assertFalse(news.is_within_hours(borderline, max_hours=24, now=now))
        self.assertFalse(news.is_within_hours(week_old, max_hours=24, now=now))
        self.assertFalse(news.is_within_hours(undated, max_hours=24, now=now))

        # Stale news item MUST NOT trigger P1 alert
        real_now = datetime.now(timezone.utc)
        stale_cand = [
            {"fp": make_fingerprint("old_n1"), "title": "OpenAI launches old model", "summary": "release SOTA", "source": "OpenAI", "url": "https://example.com/old", "published_at": (real_now - timedelta(hours=30)).isoformat()}
        ]
        res = self.engine.check_ai_news_alerts(candidates=stale_cand)
        self.assertFalse(res["sent"])
        self.assertEqual(res["reason"], "no_new")

    def test_paper_recency_and_date_format(self) -> None:
        from datetime import timezone
        now = datetime(2026, 12, 23, 14, 0, tzinfo=timezone.utc)
        new_p = {"title": "Reasoning LLM agent", "summary": "multimodal tool use", "published_at": (now - timedelta(days=3)).isoformat()}
        old_p = {"title": "Reasoning LLM agent", "summary": "multimodal tool use", "published_at": (now - timedelta(days=900)).isoformat()}
        self.assertEqual(papers.format_paper_date(new_p), "2026-12-20")
        self.assertTrue(papers.is_paper_within_days(new_p, max_days=730, now=now))
        self.assertFalse(papers.is_paper_within_days(old_p, max_days=730, now=now))
        sc_new, _ = papers.local_paper_score(new_p, now=now)
        sc_old, _ = papers.local_paper_score(old_p, now=now)
        self.assertGreater(sc_new, sc_old)

    def test_group_push_binding_and_routing(self) -> None:
        from unittest.mock import patch
        from dingtalk_bot import ConversationRouter, DingTalkSender

        router = ConversationRouter(
            state=self.state,
            llm=MagicMock(),
            sender=MagicMock(),
            memory_cache={},
            report_runners={"ai": lambda m: "ai", "papers": lambda m: "p", "github": lambda m: "g"},
            poll_timestamps_fn=lambda: {},
        )
        # Guest cannot bind
        r_guest = router.handle_message("绑定本群推送", is_admin=False, group_ctx={"group_id": "cid123", "group_title": "TestGroup"})
        self.assertIn("管理员", r_guest)
        self.assertEqual(self.state.get_push_target()["group_id"], "")

        # Admin binds group
        r_admin = router.handle_message("绑定本群推送", is_admin=True, group_ctx={"group_id": "cid123", "group_title": "TestGroup"})
        self.assertIn("仅本群", r_admin)
        self.assertEqual(self.state.get_push_target()["group_id"], "cid123")

        # Verify persistence across reload
        reloaded = StateStore(self.state_path)
        self.assertEqual(reloaded.get_push_target()["group_id"], "cid123")

        # send_push routes to group only when also_dm=False
        s = DingTalkSender()
        with patch.object(s, "send_group_markdown", return_value=True) as mock_g, \
             patch.object(s, "send_markdown", return_value=True) as mock_dm:
            self.assertTrue(s.send_push("hello", "T", state=reloaded))
            mock_g.assert_called_once_with("cid123", "hello", title="T")
            mock_dm.assert_not_called()

        # Bind group + DM
        router.handle_message("同时推送本群和私聊", is_admin=True, group_ctx={"group_id": "cid123", "group_title": "TestGroup"})
        with patch.object(s, "send_group_markdown", return_value=True) as mock_g, \
             patch.object(s, "send_markdown", return_value=True) as mock_dm:
            self.assertTrue(s.send_push("hello", "T", state=self.state))
            mock_g.assert_called_once()
            mock_dm.assert_called_once()

        # Unbind restores DM only
        router.handle_message("解绑群推送", is_admin=True)
        self.assertEqual(self.state.get_push_target()["group_id"], "")

    def test_v4_feedback_preferences_tuning(self) -> None:
        from datetime import timezone
        now = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
        self.state.adjust_preference(["diffusion"], positive=True, delta=2.0)
        self.state.adjust_preference(["crypto"], positive=False, delta=2.5)
        prefs = StateStore(self.state_path).get_preferences()
        p_good = {"title": "New diffusion policy", "summary": "robot", "published_at": now.isoformat()}
        p_bad = {"title": "New crypto policy", "summary": "robot", "published_at": now.isoformat()}
        sc_good, r_good = papers.local_paper_score(p_good, now=now, preferences=prefs)
        sc_bad, r_bad = papers.local_paper_score(p_bad, now=now, preferences=prefs)
        self.assertGreater(sc_good, sc_bad)
        self.assertIn("偏好加权", r_good)
        self.assertIn("偏好降权", r_bad)

    def test_v4_reminders_and_parser(self) -> None:
        from dingtalk_bot import _parse_reminder_rule
        now_bjt = datetime(2026, 12, 24, 14, 0, tzinfo=config.TZ_CN)
        p1 = _parse_reminder_rule("2小时后提醒我看GPU训练", now_bjt)
        self.assertIsNotNone(p1)
        self.assertEqual(p1["due_bjt"], "2026-12-24 16:00")
        self.assertEqual(p1["text"], "看GPU训练")

        p2 = _parse_reminder_rule("明天下午3点半提醒我组会", now_bjt)
        self.assertIsNotNone(p2)
        self.assertEqual(p2["due_bjt"], "2026-12-25 15:30")

        rem = self.state.add_reminder(now_bjt.timestamp() + 60, "test rem", group_id="cid_x")
        self.assertEqual(len(self.state.list_reminders()), 1)
        self.assertEqual(self.state.pop_due_reminders(now_ts=now_bjt.timestamp() + 10), [])
        fired = self.state.pop_due_reminders(now_ts=now_bjt.timestamp() + 120)
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0]["id"], rem["id"])
        self.assertEqual(self.state.list_reminders(), [])

    def test_v4_ddl_reminders_and_weekly_highlights(self) -> None:
        from sources import conferences
        fake_ddls = [
            {"name": "CVPR 2027", "days_left": 6.5, "deadline_bjt": "2026-12-31 19:59", "place": "Seattle", "link": "https://cvpr.thecvf.com"},
            {"name": "ICML 2027", "days_left": 45.0, "deadline_bjt": "2027-02-07 19:59", "place": "Vienna", "link": "https://icml.cc"},
        ]
        due1 = conferences.get_due_ddl_reminders(self.state, ddls=fake_ddls)
        self.assertEqual(len(due1), 1)
        self.assertEqual(due1[0]["threshold"], 7)
        # Deduped on 2nd call
        due2 = conferences.get_due_ddl_reminders(self.state, ddls=fake_ddls)
        self.assertEqual(due2, [])

        # Weekly highlights storage & clear
        self.state.add_weekly_highlight("paper", "Paper A", "https://arxiv.org/abs/2612.00001", score=9.2)
        self.state.add_weekly_highlight("paper", "Paper A dup", "https://arxiv.org/abs/2612.00001", score=9.2)
        self.assertEqual(len(self.state.get_weekly_highlights()), 1)
        self.state.clear_weekly_highlights()
        self.assertEqual(len(self.state.get_weekly_highlights()), 0)

    def test_v4_multi_notifier_and_web_reader_extractors(self) -> None:
        from notifiers import BaseNotifier, MultiNotifier
        from sources import web_reader
        from dingtalk_bot import _cn_indices_to_ints

        sent_a, sent_b = [], []
        class FakeN(BaseNotifier):
            def __init__(self, n, bucket):
                self.name = n
                self._b = bucket
            def send(self, markdown_text, title="KunResearch"):
                self._b.append((title, markdown_text))
                return True

        mn = MultiNotifier([FakeN("dingtalk", sent_a), FakeN("feishu", sent_b)])
        self.assertTrue(mn.send("hello world", "Test"))
        self.assertEqual(len(sent_a), 1)
        self.assertEqual(len(sent_b), 1)

        self.assertEqual(web_reader.extract_youtube_id("看看这个 https://youtu.be/dQw4w9WgXcQ?t=10"), "dQw4w9WgXcQ")
        self.assertIsNone(web_reader.extract_general_url("https://arxiv.org/abs/2108.05877"))
        self.assertEqual(web_reader.extract_general_url("总结 https://openai.com/index/hello/"), "https://openai.com/index/hello/")
        self.assertEqual(_cn_indices_to_ints("对比第 1 篇和第 3 篇"), [1, 3])

    def test_p0_reset_send_failure_retries_on_next_poll(self) -> None:
        self.state.set_baseline_initialized("resets_initialized", True)
        fail_flag = {"should_fail": True}
        delivered: list[str] = []

        def flaky_sender(msg: str) -> bool:
            if fail_flag["should_fail"]:
                return False
            delivered.append(msg)
            return True

        eng = AlertEngine(state=self.state, llm=self.llm, sender=flaky_sender)
        self.llm.judge_reset_event.return_value = {
            "is_upcoming_reset": True,
            "product": "Codex",
            "source_type": "官方计划/预告",
            "eta": "2026-12-26 05:00 (UTC+8)",
            "summary": "Tibo 预告 1pm PST 前重置",
            "confidence": 0.99,
        }
        fp = make_fingerprint("reset:codex:sched:999")
        payload = {
            "backend": "mcp",
            "items": [{
                "id": "sched:999",
                "fp": fp,
                "product": "Codex",
                "title": "[Codex 计划重置预告/Scheduled] @thsottiaux: Reset lands before 1pm PST",
                "summary": "Reset lands before 1pm PST today.",
                "url": "https://x.com/thsottiaux/status/999",
                "eta": "2026-12-26 05:00 (UTC+8)",
                "source_name": "codex-resets.com/mcp (@thsottiaux scheduled_reset)",
                "source_tier": "tracked_official",
                "raw_type": "scheduled",
                "is_upcoming_hint": True,
            }],
        }
        # First attempt fails delivery -> MUST NOT mark seen!
        r1 = eng.check_resets(payload=payload)
        self.assertEqual(r1, [])
        self.assertFalse(self.state.is_seen(fp))

        # Next poll succeeds -> delivers and marks alerted!
        fail_flag["should_fail"] = False
        r2 = eng.check_resets(payload=payload)
        self.assertEqual(len(r2), 1)
        self.assertEqual(len(delivered), 1)
        self.assertIn("2026-12-26 05:00", delivered[0])
        self.assertTrue(self.state.is_alerted(fp))


if __name__ == "__main__":
    unittest.main(verbosity=2)
