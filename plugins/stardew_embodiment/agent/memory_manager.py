"""插件独立记忆：短期流水 / 日记 / 重要事件摘要 / 记事本。"""
from __future__ import annotations

import json
import os
import shutil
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
    """原子写入 JSON 文件。"""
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
    """追加一行 JSONL。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(item, ensure_ascii=False) + "\n")

def _safe_read_json(path: Path, default: Any) -> Any:
    """读 JSON：文件缺失才返回默认值；内容损坏必须报错并备份，禁止当成空库继续写。"""
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        backup = path.with_suffix(path.suffix + f".corrupt.{int(time.time())}")
        path.replace(backup)
        raise RuntimeError(f"记忆文件损坏已备份到 {backup}: {type(exc).__name__}: {exc}") from exc

class PluginMemoryManager:
    def __init__(self, storage_dir: Optional[str] = None) -> None:
        self.root = Path(storage_dir) if storage_dir else DEFAULT_STORAGE
        self._base = self.root
        self.save_name = ""
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.traits = PersonalityTraits()
        self.long_term: List[Dict[str, Any]] = []
        self.short_term: List[Dict[str, Any]] = []
        self.game_state: Dict[str, Any] = {}
        self.diaries: List[Dict[str, Any]] = []
        self.summaries: List[Dict[str, Any]] = []
        self.notebook: List[Dict[str, Any]] = []
        self.notes: str = ""
        self.night_reports: List[Dict[str, Any]] = []
        self._day_stamp = ""
        self._today_events: List[Dict[str, Any]] = []
        self._night_done_day = ""
        self.diary_written_days: List[str] = []
        self._load()

    def _path(self, name: str) -> Path:
        """拼接记忆目录下的文件路径。"""
        return self.root / name

    def _day_path(self, day_stamp: str) -> Path:
        """当天事件流水文件路径。"""
        safe = "".join(ch if ch not in '\\/:*?"<>|' else "_" for ch in day_stamp) or "unknown-day"
        return self.root / "days" / f"{safe}.jsonl"

    def _notes_path(self, day_stamp: str) -> Path:
        """当天笔记文件路径。"""
        safe = "".join(ch if ch not in '\\/:*?"<>|' else "_" for ch in day_stamp) or "unknown-day"
        return self.root / "notes" / f"{safe}.json"

    def _diary_path(self, day_stamp: str) -> Path:
        """单日日记文件路径（人类可直接打开；diaries.json 只是索引/最近列表）。"""
        safe = "".join(ch if ch not in '\\/:*?"<>|' else "_" for ch in day_stamp) or "unknown-day"
        return self.root / "diary" / f"{safe}.json"

    @staticmethod
    def _safe_name(name: str, fallback: str) -> str:
        text = str(name or "").strip()
        safe = "".join(ch if ch not in '\\/:*?"<>|' else "_" for ch in text)[:80]
        return safe or fallback

    def set_save_scope(self, save_name: str) -> None:
        """切换到当前存档目录：data/saves/<存档名>/。

        旧版本把 memory/diaries/notes/days 直接放在 data/ 根；首次切换到某个存档时
        复制一份旧数据过去，之后各存档彻底隔离，不再串档。
        """
        clean = self._safe_name(save_name, "")
        if not clean or clean == self.save_name:
            return
        old_root = self.root
        new_root = self._base / "saves" / clean
        if new_root.resolve() == old_root.resolve():
            self.save_name = clean
            return
        self.save_name = clean
        self.root = new_root
        self.root.mkdir(parents=True, exist_ok=True)

        marker = self._base / ".legacy_migrated"
        legacy_has_data = any((self._base / n).exists() for n in ("memory.json", "diaries.json", "diary.jsonl"))
        legacy_has_data = legacy_has_data or any((self._base / d).exists() for d in ("notes", "days", "diary"))
        if legacy_has_data and not marker.exists():
            for name in ("memory.json", "diaries.json", "diary.jsonl"):
                src = self._base / name
                if src.exists() and not (self.root / name).exists():
                    try:
                        shutil.copy2(src, self.root / name)
                    except OSError:
                        pass
            for sub in ("notes", "days", "diary"):
                src = self._base / sub
                if src.exists():
                    try:
                        shutil.copytree(src, self.root / sub, dirs_exist_ok=True)
                    except OSError:
                        pass
            try:
                marker.write_text(clean, encoding="utf-8")
            except OSError:
                pass
        self._load()

    def _load(self) -> None:
        """从磁盘载入记忆与日记幂等戳。"""
        with self._lock:
            legacy = _safe_read_json(self._path("memory.json"), {})
            self.traits = PersonalityTraits(**legacy.get("traits", {}))
            self.short_term = list(legacy.get("short_term", []))
            self.game_state = dict(legacy.get("game_state", {}))
            self.summaries = list(legacy.get("summaries", legacy.get("long_term", [])))
            self.long_term = self.summaries
            self.notebook = []
            self.notes = ""
            self.night_reports = list(legacy.get("night_reports") or [])[-10:]
            self._legacy_notes = str(_safe_read_json(self._path("notes.json"), "") or "")
            diary_rows = _safe_read_json(self._path("diaries.json"), [])
            by_day: Dict[str, Dict[str, Any]] = {}
            for d in list(diary_rows) if isinstance(diary_rows, list) else []:
                if isinstance(d, dict) and d.get("day_stamp"):
                    by_day[str(d.get("day_stamp"))] = d
            for f in sorted((self.root / "diary").glob("*.json")):
                d = _safe_read_json(f, {})
                if isinstance(d, dict) and d.get("day_stamp"):
                    by_day.setdefault(str(d.get("day_stamp")), d)
            self.diaries = sorted(by_day.values(), key=lambda d: str(d.get("day_stamp") or ""), reverse=True)
            # 旧版只有 diaries.json：第一次载入时补成每天一个可读文件。
            for d in by_day.values():
                day = str(d.get("day_stamp") or "")
                if day and not self._diary_path(day).exists():
                    _atomic_write_json(self._diary_path(day), d)
            days = legacy.get("diary_written_days")
            self.diary_written_days = [str(d) for d in days] if isinstance(days, list) else []

    def save(self) -> None:
        """原子保存记忆、日记与幂等戳。"""
        with self._lock:
            _atomic_write_json(self._path("memory.json"), {
                "traits": self.traits.to_dict(),
                "short_term": self.short_term[-20:],
                "summaries": self.summaries[-80:],
                "game_state": self.game_state,
                "diary_written_days": list(self.diary_written_days)[-120:],
                "night_reports": self.night_reports[-10:],
            })
            _atomic_write_json(self._path("diaries.json"), self.diaries[-180:])

    def start_day(self, day_stamp: str, clock: str = "", location: str = "") -> None:
        """切换到新的一天并载入当天笔记。"""
        with self._lock:
            if day_stamp == self._day_stamp:
                return
            self._day_stamp = str(day_stamp or "")
            self._today_events = []
            self._night_done_day = ""
            d = _safe_read_json(self._notes_path(self._day_stamp), {})
            self.notes = str((d or {}).get("notes") or "")
            if not self.notes and getattr(self, "_legacy_notes", ""):
                self.notes = str(self._legacy_notes)
                self._legacy_notes = ""
                self._write_notes()
            row = {"ts": round(time.time(), 3), "day": self._day_stamp, "clock": clock,
                   "kind": "day_start", "text": f"新的一天：{self._day_stamp}", "location": location}
            self._today_events.append(row)
            _atomic_append_jsonl(self._day_path(self._day_stamp), row)
            # 短期记忆只服务当前这一天：昨天的执行错误/临时待办不应继续滚进今天的 prompt。
            self.short_term = []
            self.save()

    def add_event(self, kind: str, text: str, importance: int = 1,
                  clock: str = "", location: str = "", refs: Optional[Dict[str, Any]] = None) -> None:
        """写入一条当天事件流水。"""
        text = str(text or "").strip()
        if not text:
            return
        with self._lock:
            if not self._day_stamp:
                raise RuntimeError("add_event 前没有有效 day_stamp：拒绝写入无日期事件")
            row = {"ts": round(time.time(), 3), "day": self._day_stamp, "clock": str(clock or ""),
                   "kind": str(kind or "event"), "text": text[:120],
                   "importance": int(importance or 1), "location": str(location or "")}
            if refs:
                row["refs"] = refs
            self._today_events.append(row)
            self._today_events = self._today_events[-80:]
            _atomic_append_jsonl(self._day_path(self._day_stamp), row)

    def today_events(self, limit: int = 12) -> List[Dict[str, Any]]:
        """返回今天的事件列表。"""
        with self._lock:
            return [dict(e) for e in self._today_events[-int(limit or 12):]]

    def add_diary(self, day_stamp: str, weather: str, content: str, author: str = "llm") -> Dict[str, Any]:
        """按天幂等写入一篇日记。"""
        day = str(day_stamp or "").strip()
        body = str(content or "").strip()[:400]
        if not day or not body:
            raise ValueError("add_diary 需要非空 day_stamp 与 content")
        with self._lock:
            if day in self.diary_written_days:
                return {"skipped": True, "reason": "day_already_written", "day_stamp": day}
            entry = {"day_stamp": day, "weather": str(weather or ""),
                     "content": body, "author": str(author or "llm")}
            self.diaries = [d for d in self.diaries if d.get("day_stamp") != day]
            self.diaries.insert(0, entry)
            self.diaries = self.diaries[:180]
            self.diary_written_days = (list(self.diary_written_days) + [day])[-120:]
            _atomic_write_json(self._diary_path(day), entry)
            _atomic_append_jsonl(self._path("diary.jsonl"), entry)
            self.save()
            return entry
        return entry

    def add_summary(self, day_stamp: str, content: str, category: str = "milestone",
                    importance: int = 2, tags: Optional[List[str]] = None,
                    mem_id: Optional[str] = None) -> str:
        """写入一条长期摘要。"""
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
        """返回仍有效的长期摘要。"""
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

    def add_night_report(self, day_stamp: str, text: str, kind: str = "sleep") -> None:
        """记录夜间结算/升级界面读到的内容，供睡前日记和第二天主 LLM 使用。"""
        body = str(text or "").strip()
        if not body:
            return
        with self._lock:
            self.night_reports.append({"day": str(day_stamp or ""), "kind": str(kind or "sleep"),
                                       "text": body[:4000], "ts": round(time.time(), 3)})
            self.night_reports = self.night_reports[-10:]
            self.save()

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

    def build_night_prompt(self, day_stamp: str, weather: str, location: str,
                           clock: str = "") -> List[Dict[str, str]]:
        """构造睡前总结提示词。"""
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
            "my_notes": self.notes, "night_reports": self.night_reports[-3:],
        }
        return [{"role": "system", "content": system},
                {"role": "user", "content": json.dumps(user, ensure_ascii=False)}]

    def write_night_summary(self, day_stamp: str, weather: str, location: str,
                            clock: str, llm_chat_fn: Optional[Callable[[List[Dict[str, str]]], str]]) -> Dict[str, Any]:
        """睡前一次 LLM 写日记 + 少量重要摘要；失败必须暴露，禁止用模板伪造角色日记。"""
        if day_stamp in self.diary_written_days or day_stamp == self._night_done_day:
            return {"skipped": True, "reason": "today_done"}
        if llm_chat_fn is None:
            raise RuntimeError("write_night_summary 需要主 LLM，但未装配")
        raw = llm_chat_fn(self.build_night_prompt(day_stamp, weather, location, clock))
        if not str(raw or "").strip():
            raise RuntimeError("睡前总结 LLM 返回空 content（疑似 reasoning 耗尽）")
        try:
            data = json.loads(str(raw).strip())
        except Exception as exc:
            raise RuntimeError(f"睡前总结不是合法 JSON：{type(exc).__name__}: {exc}") from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"睡前总结顶层不是对象：{type(data).__name__}")
        diary = str(data.get("diary") or "").strip()
        if not diary:
            raise RuntimeError("睡前总结缺少 diary 内容")
        mem = data.get("memory")
        if mem is not None and not isinstance(mem, list):
            raise RuntimeError("睡前总结 memory 必须是数组")
        entry = self.add_diary(day_stamp, weather, diary[:400], author="llm")
        for m in (mem or []):
            if isinstance(m, dict) and m.get("content"):
                self.add_summary(day_stamp, str(m.get("content")), category=str(m.get("category") or "milestone"),
                                 importance=3)
        self._night_done_day = day_stamp
        self.save()
        return {"diary": diary[:400], "memory": mem or [], "source": "llm", "entry": entry}

    def write_daily_diary_with_llm(self, day_stamp: str, weather: str, day_events: List[str],
                                   llm_chat_fn: Callable[[List[Dict[str, str]]], str]) -> Dict[str, Any]:
        with self._lock:
            for text in day_events[-20:]:
                self.add_event("event", str(text))
        out = self.write_night_summary(day_stamp, weather, "", "", llm_chat_fn)
        return {"day_stamp": day_stamp, "weather": weather,
                "content": out.get("diary", ""), "author": out.get("source", "template")}
