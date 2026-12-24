# -*- coding: utf-8 -*-
"""Tiny atomic state.json store (fingerprints, repo star snapshots, schedule dates, counters, toggles)."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import config


def make_fingerprint(raw: str) -> str:
    norm = " ".join((raw or "").strip().lower().split())
    return hashlib.sha1(norm.encode("utf-8", errors="ignore")).hexdigest()[:16]


def today_bjt_str(now: Optional[datetime] = None) -> str:
    dt = now or datetime.now(config.TZ_CN)
    return dt.astimezone(config.TZ_CN).strftime("%Y-%m-%d")


def _default_state() -> Dict[str, Any]:
    return {
        "seen": {},  # fp -> {"ts": float, "alerted": bool, "kind": str, "title": str}
        "repo_snapshots": {},  # repo_id -> [stars, ts]
        "schedule": {
            "last_ai_report_date": "",
            "last_paper_report_date": "",
            "last_github_report_date": "",
            "last_weekly_report_date": "",
            "ddl_notified": {},  # "CVPR-2027:30d" -> True
            "retries": {},       # "YYYY-MM-DD:task" -> count
            "fail_alerted": {},  # "YYYY-MM-DD:task" -> bool
        },
        "counters": {
            "date": today_bjt_str(),
            "report_fast": 0,
            "alert_fast": 0,
            "chat_fast": 0,
            "guest_chat": 0,
            "reset_llm": 0,
            "pro": 0,
            "p1_alerts": 0,
            "last_p1_ts": 0.0,
        },
        "toggles": {
            "alerts_paused": False,
            "reset_paused": False,
            "schedule_paused": False,
            "quiet_hours_enabled": config.QUIET_HOURS_ENABLED_DEFAULT,
        },
        "baselines": {
            "resets_initialized": False,
            "scholar_initialized": False,
            "repo_watch_initialized": False,
        },
        "push_target": {
            "group_id": "",
            "group_title": "",
            "also_dm": False,
        },
        "preferences": {
            "boost": {},  # keyword -> weight (1.0 - 5.0)
            "mute": {},   # keyword -> weight (1.0 - 5.0)
        },
        "watches": {
            "repos": {},       # "owner/repo" -> {"last_tag": str, "ts": float, "user_added": bool}
            "code": {},        # "arxiv_id" -> {"title": str, "url": str, "added_ts": float, "found": bool}
            "papers": [],      # extra user-added paper queries
            "authors": [],     # extra user-added author names
        },
        "reminders": [],       # [{"id": str, "due_ts": float, "text": str, "group_id": str, "creator_id": str}]
        "weekly_highlights": [],  # [{"ts": float, "kind": str, "title": str, "url": str, "score": float}]
    }


class StateStore:
    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path else config.STATE_FILE
        self._lock = threading.RLock()
        self._data: Dict[str, Any] = _default_state()
        self._load()

    def _merge_defaults(self, loaded: Dict[str, Any]) -> Dict[str, Any]:
        base = _default_state()
        for k, v in loaded.items():
            if k in base and isinstance(base[k], dict) and isinstance(v, dict):
                merged = dict(base[k])
                merged.update(v)
                base[k] = merged
            else:
                base[k] = v
        return base

    def _load(self) -> None:
        with self._lock:
            if not self.path.exists():
                self._data = _default_state()
                self._save_unlocked()
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                self._data = self._merge_defaults(raw if isinstance(raw, dict) else {})
            except Exception:
                self._data = _default_state()
            self._rollover_day_unlocked()
            self.prune(save=False)
            self._save_unlocked()

    def _save_unlocked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        payload = json.dumps(self._data, ensure_ascii=False, separators=(",", ":"))
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, self.path)

    def save(self) -> None:
        with self._lock:
            self._save_unlocked()

    def size_bytes(self) -> int:
        with self._lock:
            try:
                return self.path.stat().st_size if self.path.exists() else 0
            except OSError:
                return 0

    def _rollover_day_unlocked(self, now: Optional[datetime] = None) -> None:
        today = today_bjt_str(now)
        c = self._data["counters"]
        if c.get("date") != today:
            last_p1_ts = float(c.get("last_p1_ts", 0.0))
            self._data["counters"] = {
                "date": today,
                "report_fast": 0,
                "alert_fast": 0,
                "chat_fast": 0,
                "guest_chat": 0,
                "reset_llm": 0,
                "pro": 0,
                "p1_alerts": 0,
                "last_p1_ts": last_p1_ts,
            }
            # Clean old retry markers
            sched = self._data["schedule"]
            sched["retries"] = {k: v for k, v in sched.get("retries", {}).items() if k.startswith(today)}
            sched["fail_alerted"] = {k: v for k, v in sched.get("fail_alerted", {}).items() if k.startswith(today)}

    def prune(self, now_ts: Optional[float] = None, save: bool = True) -> int:
        """Remove expired fingerprints and repo snapshots, enforcing hard size caps."""
        now = now_ts if now_ts is not None else time.time()
        removed = 0
        with self._lock:
            seen_cutoff = now - config.SEEN_TTL_DAYS * 86400
            seen = self._data["seen"]
            kept_seen = {k: v for k, v in seen.items() if float(v.get("ts", 0)) >= seen_cutoff}
            removed += len(seen) - len(kept_seen)
            if len(kept_seen) > config.SEEN_MAX_ENTRIES:
                ordered = sorted(kept_seen.items(), key=lambda kv: float(kv[1].get("ts", 0)), reverse=True)
                removed += len(ordered) - config.SEEN_MAX_ENTRIES
                kept_seen = dict(ordered[: config.SEEN_MAX_ENTRIES])
            self._data["seen"] = kept_seen

            snap_cutoff = now - config.REPO_SNAPSHOT_TTL_DAYS * 86400
            snaps = self._data["repo_snapshots"]
            kept_snaps = {k: v for k, v in snaps.items() if isinstance(v, list) and len(v) >= 2 and float(v[1]) >= snap_cutoff}
            removed += len(snaps) - len(kept_snaps)
            if len(kept_snaps) > config.REPO_SNAPSHOT_MAX_ENTRIES:
                ordered_s = sorted(kept_snaps.items(), key=lambda kv: float(kv[1][1]), reverse=True)
                removed += len(ordered_s) - config.REPO_SNAPSHOT_MAX_ENTRIES
                kept_snaps = dict(ordered_s[: config.REPO_SNAPSHOT_MAX_ENTRIES])
            self._data["repo_snapshots"] = kept_snaps

            # Prune old code watches (> 90d) and old weekly highlights (> 10d)
            code_w = self._data.setdefault("watches", {}).setdefault("code", {})
            code_cutoff = now - 90 * 86400
            self._data["watches"]["code"] = {
                k: v for k, v in code_w.items()
                if isinstance(v, dict) and float(v.get("added_ts", now)) >= code_cutoff and not v.get("found")
            }
            wh = self._data.get("weekly_highlights") or []
            wh_cutoff = now - 10 * 86400
            self._data["weekly_highlights"] = [x for x in wh if isinstance(x, dict) and float(x.get("ts", 0)) >= wh_cutoff][-45:]

            if save:
                self._save_unlocked()
        return removed

    # --- Fingerprints / dedup ---
    def is_seen(self, fp: str) -> bool:
        with self._lock:
            return fp in self._data["seen"]

    def is_alerted(self, fp: str) -> bool:
        with self._lock:
            entry = self._data["seen"].get(fp)
            return bool(entry and entry.get("alerted"))

    def mark_seen(self, fp: str, kind: str, title: str = "", alerted: bool = False, now_ts: Optional[float] = None) -> None:
        ts = now_ts if now_ts is not None else time.time()
        short_title = " ".join((title or "").split())[:64]
        with self._lock:
            prev = self._data["seen"].get(fp)
            merged_alerted = bool(alerted or (prev and prev.get("alerted")))
            self._data["seen"][fp] = {
                "ts": round(ts, 1),
                "alerted": merged_alerted,
                "kind": kind,
                "title": short_title or (prev.get("title", "") if prev else ""),
            }
            if len(self._data["seen"]) > config.SEEN_MAX_ENTRIES + 40:
                self.prune(now_ts=ts, save=False)
            self._save_unlocked()

    def mark_seen_bulk(self, entries: List[Tuple[str, str, str, bool]], now_ts: Optional[float] = None) -> None:
        ts = now_ts if now_ts is not None else time.time()
        with self._lock:
            for fp, kind, title, alerted in entries:
                prev = self._data["seen"].get(fp)
                merged_alerted = bool(alerted or (prev and prev.get("alerted")))
                self._data["seen"][fp] = {
                    "ts": round(ts, 1),
                    "alerted": merged_alerted,
                    "kind": kind,
                    "title": " ".join((title or "").split())[:64],
                }
            if len(self._data["seen"]) > config.SEEN_MAX_ENTRIES + 40:
                self.prune(now_ts=ts, save=False)
            self._save_unlocked()

    # --- Repo star snapshots ---
    def get_repo_snapshot(self, repo_id: str) -> Optional[Tuple[int, float]]:
        with self._lock:
            val = self._data["repo_snapshots"].get(str(repo_id))
            if isinstance(val, list) and len(val) >= 2:
                return int(val[0]), float(val[1])
            return None

    def update_repo_snapshot(self, repo_id: str, stars: int, now_ts: Optional[float] = None) -> Optional[Tuple[int, float]]:
        """Update snapshot and return previous (stars, ts) if present."""
        ts = now_ts if now_ts is not None else time.time()
        key = str(repo_id)
        with self._lock:
            prev_raw = self._data["repo_snapshots"].get(key)
            prev = (int(prev_raw[0]), float(prev_raw[1])) if isinstance(prev_raw, list) and len(prev_raw) >= 2 else None
            self._data["repo_snapshots"][key] = [int(stars), round(ts, 1)]
            self._save_unlocked()
            return prev

    # --- Baselines ---
    def is_baseline_initialized(self, name: str) -> bool:
        with self._lock:
            return bool(self._data["baselines"].get(name, False))

    def set_baseline_initialized(self, name: str, value: bool = True) -> None:
        with self._lock:
            self._data["baselines"][name] = bool(value)
            self._save_unlocked()

    # --- Proactive Push Target (DM vs bound group chat) ---
    def get_push_target(self) -> Dict[str, Any]:
        with self._lock:
            pt = self._data.get("push_target") or {}
            return {
                "group_id": str(pt.get("group_id") or ""),
                "group_title": str(pt.get("group_title") or ""),
                "also_dm": bool(pt.get("also_dm", False)),
            }

    def set_push_target(self, group_id: str, group_title: str = "", also_dm: bool = False) -> None:
        with self._lock:
            self._data["push_target"] = {
                "group_id": str(group_id or "").strip(),
                "group_title": str(group_title or "").strip()[:60],
                "also_dm": bool(also_dm),
            }
            self._save_unlocked()

    # --- Positive / Negative Feedback Preferences ---
    def get_preferences(self) -> Dict[str, Dict[str, float]]:
        with self._lock:
            p = self._data.get("preferences") or {}
            return {"boost": dict(p.get("boost") or {}), "mute": dict(p.get("mute") or {})}

    def adjust_preference(self, terms: List[str], positive: bool = True, delta: float = 1.0) -> List[str]:
        cleaned = [t.strip().lower()[:40] for t in terms if t and len(t.strip()) >= 2]
        if not cleaned:
            return []
        with self._lock:
            prefs = self._data.setdefault("preferences", {"boost": {}, "mute": {}})
            target = prefs.setdefault("boost" if positive else "mute", {})
            opposite = prefs.setdefault("mute" if positive else "boost", {})
            for term in cleaned:
                opposite.pop(term, None)
                target[term] = round(min(5.0, float(target.get(term, 0.0)) + delta), 2)
            # Keep compact (max 40 terms per bucket)
            if len(target) > 40:
                top = sorted(target.items(), key=lambda kv: kv[1], reverse=True)[:40]
                prefs["boost" if positive else "mute"] = dict(top)
            self._save_unlocked()
        return cleaned

    def reset_preferences(self) -> None:
        with self._lock:
            self._data["preferences"] = {"boost": {}, "mute": {}}
            self._save_unlocked()

    # --- Watches: Repos, Paper Code Radar, Extra Papers & Authors ---
    def get_watches(self) -> Dict[str, Any]:
        with self._lock:
            w = self._data.get("watches") or {}
            return {
                "repos": dict(w.get("repos") or {}),
                "code": dict(w.get("code") or {}),
                "papers": list(w.get("papers") or []),
                "authors": list(w.get("authors") or []),
            }

    def upsert_repo_watch(self, full_name: str, last_tag: Optional[str] = None, user_added: bool = False) -> Optional[str]:
        key = full_name.strip()
        with self._lock:
            repos = self._data.setdefault("watches", {}).setdefault("repos", {})
            prev = repos.get(key) or {}
            prev_tag = prev.get("last_tag")
            repos[key] = {
                "last_tag": last_tag if last_tag is not None else (prev_tag or ""),
                "ts": round(time.time(), 1),
                "user_added": bool(user_added or prev.get("user_added")),
            }
            self._save_unlocked()
            return prev_tag

    def remove_repo_watch(self, full_name: str) -> bool:
        with self._lock:
            repos = self._data.setdefault("watches", {}).setdefault("repos", {})
            if full_name in repos:
                repos.pop(full_name)
                self._save_unlocked()
                return True
        return False

    def add_code_watch(self, arxiv_id: str, title: str, url: str) -> None:
        with self._lock:
            cw = self._data.setdefault("watches", {}).setdefault("code", {})
            cw[arxiv_id] = {"title": title[:100], "url": url, "added_ts": round(time.time(), 1), "found": False}
            if len(cw) > 30:
                ordered = sorted(cw.items(), key=lambda kv: float(kv[1].get("added_ts", 0)), reverse=True)[:30]
                self._data["watches"]["code"] = dict(ordered)
            self._save_unlocked()

    def mark_code_watch_found(self, arxiv_id: str) -> None:
        with self._lock:
            cw = self._data.setdefault("watches", {}).setdefault("code", {})
            if arxiv_id in cw:
                cw[arxiv_id]["found"] = True
                self._save_unlocked()

    def add_watched_paper(self, query: str) -> None:
        q = query.strip()[:120]
        if not q:
            return
        with self._lock:
            lst = self._data.setdefault("watches", {}).setdefault("papers", [])
            if q not in lst:
                lst.append(q)
                self._data["watches"]["papers"] = lst[-20:]
                self._save_unlocked()

    def add_watched_author(self, name: str) -> None:
        n = name.strip()[:80]
        if not n:
            return
        with self._lock:
            lst = self._data.setdefault("watches", {}).setdefault("authors", [])
            if n not in lst:
                lst.append(n)
                self._data["watches"]["authors"] = lst[-20:]
                self._save_unlocked()

    # --- Natural Language Reminders ---
    def add_reminder(self, due_ts: float, text: str, group_id: str = "", creator_id: str = "") -> Dict[str, Any]:
        rid = make_fingerprint(f"{due_ts}:{text}:{time.time()}")[:6]
        entry = {
            "id": rid,
            "due_ts": round(float(due_ts), 1),
            "text": text.strip()[:180],
            "group_id": group_id,
            "creator_id": creator_id,
        }
        with self._lock:
            rems = self._data.setdefault("reminders", [])
            rems.append(entry)
            rems.sort(key=lambda x: float(x.get("due_ts", 0)))
            self._data["reminders"] = rems[:50]
            self._save_unlocked()
        return entry

    def list_reminders(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in (self._data.get("reminders") or [])]

    def pop_due_reminders(self, now_ts: Optional[float] = None) -> List[Dict[str, Any]]:
        ts = now_ts if now_ts is not None else time.time()
        with self._lock:
            rems = self._data.get("reminders") or []
            due = [r for r in rems if float(r.get("due_ts", 0)) <= ts]
            if due:
                self._data["reminders"] = [r for r in rems if float(r.get("due_ts", 0)) > ts]
                self._save_unlocked()
            return due

    def delete_reminder(self, rid_or_index: str) -> Optional[Dict[str, Any]]:
        key = rid_or_index.strip()
        with self._lock:
            rems = self._data.get("reminders") or []
            if key.isdigit():
                idx = int(key) - 1
                if 0 <= idx < len(rems):
                    removed = rems.pop(idx)
                    self._save_unlocked()
                    return removed
            for i, r in enumerate(rems):
                if r.get("id") == key:
                    removed = rems.pop(i)
                    self._save_unlocked()
                    return removed
        return None

    # --- Weekly Digest Highlights ---
    def add_weekly_highlight(self, kind: str, title: str, url: str, score: float = 0.0, now_ts: Optional[float] = None) -> None:
        ts = now_ts if now_ts is not None else time.time()
        with self._lock:
            wh = self._data.setdefault("weekly_highlights", [])
            if any(x.get("url") == url for x in wh):
                return
            wh.append({"ts": round(ts, 1), "kind": kind, "title": title[:110], "url": url, "score": round(float(score), 1)})
            self._data["weekly_highlights"] = wh[-45:]
            self._save_unlocked()

    def get_weekly_highlights(self, days: int = 7, now_ts: Optional[float] = None) -> List[Dict[str, Any]]:
        ts = now_ts if now_ts is not None else time.time()
        cutoff = ts - days * 86400
        with self._lock:
            return [dict(x) for x in (self._data.get("weekly_highlights") or []) if float(x.get("ts", 0)) >= cutoff]

    def clear_weekly_highlights(self) -> None:
        with self._lock:
            self._data["weekly_highlights"] = []
            self._save_unlocked()

    # --- Conference DDL Reminder Dedup ---
    def is_ddl_notified(self, key: str) -> bool:
        with self._lock:
            return bool(self._data["schedule"].get("ddl_notified", {}).get(key, False))

    def mark_ddl_notified(self, key: str) -> None:
        with self._lock:
            dn = self._data["schedule"].setdefault("ddl_notified", {})
            dn[key] = True
            if len(dn) > 100:
                keys = list(dn.keys())[-80:]
                self._data["schedule"]["ddl_notified"] = {k: dn[k] for k in keys}
            self._save_unlocked()

    # --- Persisted Toggles ---
    def get_toggle(self, key: str, default: bool = False) -> bool:
        with self._lock:
            return bool(self._data["toggles"].get(key, default))

    def set_toggle(self, key: str, value: bool) -> None:
        with self._lock:
            self._data["toggles"][key] = bool(value)
            self._save_unlocked()

    def get_all_toggles(self) -> Dict[str, bool]:
        with self._lock:
            return dict(self._data["toggles"])

    # --- Counters & Quotas ---
    def get_counters(self, now: Optional[datetime] = None) -> Dict[str, Any]:
        with self._lock:
            self._rollover_day_unlocked(now)
            return dict(self._data["counters"])

    def increment_counter(self, key: str, amount: int = 1, now: Optional[datetime] = None) -> int:
        with self._lock:
            self._rollover_day_unlocked(now)
            new_val = int(self._data["counters"].get(key, 0)) + amount
            self._data["counters"][key] = new_val
            self._save_unlocked()
            return new_val

    def record_p1_push(self, count: int = 1, now_ts: Optional[float] = None, now: Optional[datetime] = None) -> None:
        ts = now_ts if now_ts is not None else time.time()
        with self._lock:
            self._rollover_day_unlocked(now)
            self._data["counters"]["p1_alerts"] = int(self._data["counters"].get("p1_alerts", 0)) + count
            self._data["counters"]["last_p1_ts"] = round(ts, 1)
            self._save_unlocked()

    # --- Schedule Dates & Retries ---
    def get_last_run_date(self, field: str) -> str:
        with self._lock:
            return str(self._data["schedule"].get(field, ""))

    def set_last_run_date(self, field: str, date_str: str) -> None:
        with self._lock:
            self._data["schedule"][field] = date_str
            self._save_unlocked()

    def get_retry_count(self, task: str, date_str: str) -> int:
        with self._lock:
            return int(self._data["schedule"].get("retries", {}).get(f"{date_str}:{task}", 0))

    def increment_retry(self, task: str, date_str: str) -> int:
        with self._lock:
            key = f"{date_str}:{task}"
            retries = self._data["schedule"].setdefault("retries", {})
            val = int(retries.get(key, 0)) + 1
            retries[key] = val
            self._save_unlocked()
            return val

    def is_fail_alerted(self, task: str, date_str: str) -> bool:
        with self._lock:
            return bool(self._data["schedule"].get("fail_alerted", {}).get(f"{date_str}:{task}", False))

    def mark_fail_alerted(self, task: str, date_str: str) -> None:
        with self._lock:
            self._data["schedule"].setdefault("fail_alerted", {})[f"{date_str}:{task}"] = True
            self._save_unlocked()

    def summary_stats(self) -> Dict[str, Any]:
        with self._lock:
            self._rollover_day_unlocked()
            return {
                "size_kb": round(self.size_bytes() / 1024.0, 2),
                "seen_count": len(self._data["seen"]),
                "repo_snapshots": len(self._data["repo_snapshots"]),
                "counters": dict(self._data["counters"]),
                "toggles": dict(self._data["toggles"]),
                "schedule": {
                    "ai": self._data["schedule"].get("last_ai_report_date", ""),
                    "paper": self._data["schedule"].get("last_paper_report_date", ""),
                    "github": self._data["schedule"].get("last_github_report_date", ""),
                },
            }
