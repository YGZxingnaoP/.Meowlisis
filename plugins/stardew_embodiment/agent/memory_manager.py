# -*- coding: utf-8 -*-
"""插件独立记忆：短期流水 / 日记 / 重要事件摘要 / 记事本。

严格隔离：只写插件自己的 data/，不 import、不读写主项目记忆库。
- 短期：当天事件流水（跨天清零，进当天决策 prompt）。
- 日记：每天睡前一条，存档但不自动召回（只有用户明确问日记才读）。
- 记忆摘要：只收 NPC 相关 / 存档发展 / 风险 / 里程碑，少量，可被召回。
- 记事本：LLM 认为“以后要办但现在不急”的事，带优先级/截止日，完成即删。
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .schemas import PersonalityTraits

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_STORAGE = PLUGIN_ROOT / "data"

PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}
SUMMARY_CATEGORIES = ("npc", "save", "risk", "milestone", "experience")


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def _atomic_append_jsonl(path: Path, item: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(item, ensure_ascii=False) + "\n")


def _safe_read_json(path: Path, default: Any) -> Any:
    try:
        if not path.exists():
            return default
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


class PluginMemoryManager:
    def __init__(self, storage_dir: Optional[str] = None) -> None:
        self.root = Path(storage_dir) if storage_dir else DEFAULT_STORAGE
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.traits = PersonalityTraits()
        self.long_term: List[Dict[str, Any]] = []   # 兼容旧字段，等同 summaries
        self.short_term: List[Dict[str, Any]] = []   # 兼容旧字段，只保留最近错误/建议
        self.game_state: Dict[str, Any] = {}
        self.diaries: List[Dict[str, Any]] = []
        self.summaries: List[Dict[str, Any]] = []
        self.notebook: List[Dict[str, Any]] = []
        self.notes: str = ""
        self._day_stamp = ""
        self._today_events: List[Dict[str, Any]] = []
        self._night_done_day = ""
        self._load()

    # ---------------- 路径 ----------------
    def _path(self, name: str) -> Path:
        return self.root / name

    def _day_path(self, day_stamp: str) -> Path:
        safe = "".join(ch if ch not in '\\/:*?"<>|' else "_" for ch in day_stamp) or "unknown-day"
        return self.root / "days" / f"{safe}.jsonl"

    def _notes_path(self, day_stamp: str) -> Path:
        safe = "".join(ch if ch not in '\\/:*?"<>|' else "_" for ch in day_stamp) or "unknown-day"
        return self.root / "notes" / f"{safe}.json"

    # ---------------- 载入 / 保存 ----------------
    def _load(self) -> None:
        with self._lock:
            legacy = _safe_read_json(self._path("memory.json"), {})
            self.traits = PersonalityTraits(**legacy.get("traits", {}))
            self.short_term = list(legacy.get("short_term", []))
            self.game_state = dict(legacy.get("game_state", {}))
            self.summaries = list(legacy.get("summaries", legacy.get("long_term", [])))
            self.long_term = self.summaries
            self.notebook = []
            self.notes = ""
            self._legacy_notes = str(_safe_read_json(self._path("notes.json"), "") or "")
            diary_rows = _safe_read_json(self._path("diaries.json"), [])
            self.diaries = list(diary_rows) if isinstance(diary_rows, list) else []

    def save(self) -> None:
        with self._lock:
            _atomic_write_json(self._path("memory.json"), {
                "traits": self.traits.to_dict(),
                "short_term": self.short_term[-20:],
                "summaries": self.summaries[-80:],
                "game_state": self.game_state,
            })
            _atomic_write_json(self._path("diaries.json"), self.diaries[-180:])

    # ---------------- 当天流水 ----------------
    def start_day(self, day_stamp: str, clock: str = "", location: str = "") -> None:
        with self._lock:
            if day_stamp == self._day_stamp:
                return
            self._day_stamp = str(day_stamp or "")
            self._today_events = []
            self._night_done_day = ""
            try:
                d = _safe_read_json(self._notes_path(self._day_stamp), {})
                self.notes = str((d or {}).get("notes") or "")
            except Exception:  # noqa: BLE001
                self.notes = ""
            if not self.notes and getattr(self, "_legacy_notes", ""):
                self.notes = str(self._legacy_notes)
                self._legacy_notes = ""
                self._write_notes()
            row = {"ts": round(time.time(), 3), "day": self._day_stamp, "clock": clock,
                   "kind": "day_start", "text": f"新的一天：{self._day_stamp}", "location": location}
            self._today_events.append(row)
            _atomic_append_jsonl(self._day_path(self._day_stamp), row)

    def add_event(self, kind: str, text: str, importance: int = 1,
                  clock: str = "", location: str = "", refs: Optional[Dict[str, Any]] = None) -> None:
        text = str(text or "").strip()
        if not text:
            return
        with self._lock:
            if not self._day_stamp:
                self._day_stamp = time.strftime("Y?-Unknown-%d")
            row = {"ts": round(time.time(), 3), "day": self._day_stamp, "clock": str(clock or ""),
                   "kind": str(kind or "event"), "text": text[:120],
                   "importance": int(importance or 1), "location": str(location or "")}
            if refs:
                row["refs"] = refs
            self._today_events.append(row)
            self._today_events = self._today_events[-80:]
            _atomic_append_jsonl(self._day_path(self._day_stamp), row)

    def today_events(self, limit: int = 12) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(e) for e in self._today_events[-int(limit or 12):]]

    # ---------------- 日记 / 摘要 ----------------
    def add_diary(self, day_stamp: str, weather: str, content: str) -> Dict[str, Any]:
        entry = {"day_stamp": str(day_stamp), "weather": str(weather or ""),
                 "content": str(content or "").strip()[:400], "author": "llm_or_template"}
        with self._lock:
            # 同一天只保留一条
            self.diaries = [d for d in self.diaries if d.get("day_stamp") != entry["day_stamp"]]
            self.diaries.insert(0, entry)
            self.diaries = self.diaries[:180]
            _atomic_append_jsonl(self._path("diary.jsonl"), entry)
            self.save()
        return entry

    def add_summary(self, day_stamp: str, content: str, category: str = "milestone",
                    importance: int = 2, tags: Optional[List[str]] = None,
                    mem_id: Optional[str] = None) -> str:
        mid = mem_id or f"sm_{uuid.uuid4().hex[:8]}"
        row = {
            "id": mid, "day_stamp": str(day_stamp), "category": str(category or "milestone"),
            "content": str(content or "").strip()[:160], "importance": int(importance or 2),
            "tags": [str(t)[:12] for t in (tags or [])][:3],
            "status": "active", "created_ts": round(time.time(), 3),
        }
        with self._lock:
            self.summaries.insert(0, row)
            self.summaries = self.summaries[:80]
            self.long_term = self.summaries
            self.save()
        return mid

    def active_summaries(self, limit: int = 6) -> List[Dict[str, Any]]:
        with self._lock:
            rows = [m for m in self.summaries if m.get("status", "active") == "active"]
            rows.sort(key=lambda m: (-int(m.get("importance") or 0), m.get("day_stamp", "")), reverse=False)
            return [dict(m) for m in rows[:int(limit or 6)]]

    @staticmethod
    def _grams(text: str) -> set:
        s = str(text or "").replace(" ", "")
        return {s[i:i + 2] for i in range(max(0, len(s) - 1)) if s[i:i + 2].strip()}

    def recall(self, query: str, limit: int = 6) -> List[Dict[str, Any]]:
        """本地 2-gram 召回：不调 LLM；query 为空则退回最近/高重要度摘要。"""
        rows = [m for m in self.summaries if m.get("status", "active") == "active"]
        if not rows:
            return []
        q = self._grams(query)
        if not q:
            return self.active_summaries(limit=limit)
        scored = []
        for m in rows:
            text = str(m.get("content") or "")
            tags = " ".join(m.get("tags") or [])
            content = self._grams(text + " " + tags)
            overlap = len(q & content)
            score = overlap + int(m.get("importance") or 0) * 0.2
            if overlap:
                scored.append((score, m))
        scored.sort(key=lambda x: (-x[0], x[1].get("day_stamp", "")))
        if scored:
            return [dict(m) for _, m in scored[:int(limit or 6)]]
        return self.active_summaries(limit=limit)

    # 兼容旧接口
    def active_long_term(self, limit: int = 6) -> List[Dict[str, Any]]:
        return self.active_summaries(limit=limit)

    def add_long_term(self, day_stamp: str, category: str, content: str,
                      emotion: str = "平静", mem_id: Optional[str] = None) -> str:
        return self.add_summary(day_stamp, content, category=category, mem_id=mem_id)

    def resolve_long_term(self, mem_id: str, day_stamp: str, resolution_note: str) -> bool:
        with self._lock:
            for m in self.summaries:
                if m.get("id") == mem_id:
                    m["status"] = "resolved"
                    m["resolved_day"] = day_stamp
                    self.add_summary(day_stamp, resolution_note, category="experience")
                    return True
        return False

    def add_short_term(self, content: str, source: str = "game") -> None:
        with self._lock:
            self.short_term.append({"source": source, "content": str(content)[:200]})
            self.short_term = self.short_term[-20:]
            self.save()

    # ---------------- 记事本 / 当天 notes ----------------
    def _write_notes(self) -> None:
        day = self._day_stamp or "unknown-day"
        path = self._notes_path(day)
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(path, {"day": day, "notes": self.notes})

    def set_note(self, text: str) -> None:
        """LLM 自己写的短记；按日期分文件，不堆在 notes.json。"""
        with self._lock:
            self.notes = str(text or "")[:2000]
            self._write_notes()

    def notebook_pending(self, limit: int = 6) -> List[Dict[str, Any]]:
        # notebook 已删除；待办不再机械保存。
        return []

    def apply_todo_ops(self, ops: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
        # notebook 已删除；LLM 的 todos 不再落盘，避免重复无意义内容。
        return []

    # ---------------- 睡前一次调用 ----------------
    def build_night_prompt(self, day_stamp: str, weather: str, location: str,
                           clock: str = "") -> List[Dict[str, str]]:
        events = [e.get("text") for e in self._today_events[-20:] if e.get("kind") != "day_start"]
        summaries = [m.get("content") for m in self.active_summaries(limit=5)]
        system = (
            "你是星露谷角色本人，睡前写今天的记录。只输出 JSON：\n"
            '{"diary":"1-3句第一人称日记","memory":[{"content":"重要事件","category":"npc|save|risk|milestone"}]}\n'
            "规则：\n"
            "1) diary 每天都写，简短，不召回，只存档。\n"
            "2) memory 只收今天真正重要的事：NPC 好感/任务/剧情、存档发展、风险事件、里程碑；最多 3 条；"
            "没有重要的事就写空数组，不要拿日常流水凑数。\n"
            "3) 不要解释 JSON，不要写分析。"
        )
        user = {
            "game_day": day_stamp, "weather": weather, "location": location, "game_clock": clock,
            "today_events": events, "active_summaries": summaries,
            "my_notes": self.notes,
        }
        return [{"role": "system", "content": system},
                {"role": "user", "content": json.dumps(user, ensure_ascii=False)}]

    def write_night_summary(self, day_stamp: str, weather: str, location: str,
                            clock: str, llm_chat_fn: Optional[Callable[[List[Dict[str, str]]], str]]) -> Dict[str, Any]:
        """睡前一次 LLM：日记 + 少量重要摘要 + 可选待办；失败用模板，绝不重试。"""
        if day_stamp == self._night_done_day:
            return {"skipped": True, "reason": "today_done"}
        result: Dict[str, Any] = {"diary": "", "memory": [], "source": "template"}
        if llm_chat_fn is not None:
            try:
                raw = llm_chat_fn(self.build_night_prompt(day_stamp, weather, location, clock))
                data = json.loads(str(raw or "").strip())
                if isinstance(data, dict):
                    diary = str(data.get("diary") or "").strip()
                    if diary:
                        result["diary"] = diary[:400]
                    mem = data.get("memory")
                    if isinstance(mem, list):
                        result["memory"] = [m for m in mem if isinstance(m, dict) and m.get("content")][:3]
                    result["source"] = "llm"
            except Exception as exc:  # noqa: BLE001
                result["error"] = f"{type(exc).__name__}: {exc}"
        if not result["diary"]:
            done = [e.get("text") for e in self._today_events[-6:] if e.get("kind") != "day_start"]
            tail = "；".join(t for t in done[-3:] if t) or "没什么特别的事"
            result["diary"] = f"今天在{location or '星露谷'}忙了一天：{tail}。"[:400]
        self.add_diary(day_stamp, weather, result["diary"])
        for m in result["memory"]:
            self.add_summary(day_stamp, str(m.get("content")), category=str(m.get("category") or "milestone"),
                             importance=3)
        self._night_done_day = day_stamp
        self.save()
        return result

    # ---------------- 兼容旧接口 ----------------
    def write_daily_diary_with_llm(self, day_stamp: str, weather: str, day_events: List[str],
                                   llm_chat_fn: Callable[[List[Dict[str, str]]], str]) -> Dict[str, Any]:
        with self._lock:
            for text in day_events[-20:]:
                self.add_event("event", str(text))
        out = self.write_night_summary(day_stamp, weather, "", "", llm_chat_fn)
        return {"day_stamp": day_stamp, "weather": weather,
                "content": out.get("diary", ""), "author": out.get("source", "template")}
