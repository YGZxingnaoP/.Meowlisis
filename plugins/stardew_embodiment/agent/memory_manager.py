# -*- coding: utf-8 -*-
"""
MemoryManager: 插件独立存储的四类记忆 + LLM 自主写日记
严格隔离：仅持久化在插件本地目录（data/stardew_embodiment/），不写入 Meowlisis 主链路记忆库。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .schemas import PersonalityTraits


class PluginMemoryManager:
    def __init__(self, storage_dir: str | Path = "character/plugin_data/stardew_embodiment") -> None:
        self.root = Path(storage_dir)
        self.root.mkdir(parents=True, exist_ok=True)
        self.traits = PersonalityTraits()
        self.long_term: List[Dict[str, Any]] = []
        self.short_term: List[Dict[str, Any]] = []
        self.game_state: Dict[str, Any] = {}
        self.diaries: List[Dict[str, Any]] = []
        self._load()

    def rebind(self, storage_dir: str | Path) -> None:
        """切换存档/用户隔离目录，并重新加载该目录下的记忆。"""
        self.root = Path(storage_dir)
        self.root.mkdir(parents=True, exist_ok=True)
        self.traits = PersonalityTraits()
        self.long_term = []
        self.short_term = []
        self.game_state = {}
        self.diaries = []
        self._load()

    def _path(self, name: str) -> Path:
        return self.root / name

    def _load(self) -> None:
        if self._path("memory.json").exists():
            data = json.loads(self._path("memory.json").read_text(encoding="utf-8"))
            self.traits = PersonalityTraits(**data.get("traits", {}))
            self.long_term = data.get("long_term", [])
            self.short_term = data.get("short_term", [])
            self.game_state = data.get("game_state", {})
        if self._path("diaries.json").exists():
            self.diaries = json.loads(self._path("diaries.json").read_text(encoding="utf-8"))

    def save(self) -> None:
        payload = {
            "traits": self.traits.to_dict(),
            "long_term": self.long_term[-60:],
            "short_term": self.short_term[-20:],
            "game_state": self.game_state,
        }
        self._path("memory.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self._path("diaries.json").write_text(
            json.dumps(self.diaries[-30:], ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def add_short_term(self, content: str, source: str = "game") -> None:
        self.short_term.append({"source": source, "content": content})
        self.short_term = self.short_term[-20:]
        self.save()

    def add_long_term(
        self,
        day_stamp: str,
        category: str,
        content: str,
        emotion: str = "平静",
        mem_id: Optional[str] = None,
    ) -> str:
        mid = mem_id or f"lt_{len(self.long_term) + 1}_{day_stamp}"
        self.long_term.insert(
            0,
            {
                "id": mid,
                "day_stamp": day_stamp,
                "category": category,
                "content": content,
                "emotion": emotion,
                "status": "active",  # active | resolved | expired（防跨天无限重复同一动机）
            },
        )
        self.save()
        return mid

    def active_long_term(self, limit: int = 6) -> List[Dict[str, Any]]:
        """仅返回尚未完结的长期动机与关键记忆，供主 LLM 参考。"""
        return [m for m in self.long_term if m.get("status", "active") == "active"][:limit]

    def resolve_long_term(self, mem_id: str, day_stamp: str, resolution_note: str) -> bool:
        """事件完结闭环：例如复仇成功后将旧执念标为 resolved，并写入新的成长记忆。"""
        for m in self.long_term:
            if m.get("id") == mem_id:
                m["status"] = "resolved"
                m["resolved_day"] = day_stamp
                self.add_long_term(day_stamp, "experience", resolution_note, emotion="痛快释然")
                return True
        return False

    def write_daily_diary_with_llm(
        self,
        day_stamp: str,
        weather: str,
        day_events: List[str],
        llm_chat_fn: Callable[[List[Dict[str, str]]], str],
    ) -> Dict[str, Any]:
        """由主 LLM 自主撰写第一人称日记（保留数字人真实心境与长期动机，并检查哪些执念已完结）。"""
        active_mems = self.active_long_term(limit=5)
        prompt = (
            f"你是星露谷里的数字人，性格参数：{json.dumps(self.traits.to_dict(), ensure_ascii=False)}\n"
            f"当前未完结长期念头：{json.dumps(active_mems, ensure_ascii=False)}\n"
            f"今天是 {day_stamp}（{weather}）。今天发生的关键事件：\n"
            + "\n".join(f"- {e}" for e in day_events[-12:])
            + "\n请用第一人称写一篇 80~140 字的星露谷日记，包含你的真实情绪、吐槽或明天的念头。"
        )
        diary_text = llm_chat_fn(
            [
                {"role": "system", "content": "用自然真人的第一人称口吻写日记，不要模板腔。"},
                {"role": "user", "content": prompt},
            ]
        ).strip()
        entry = {
            "day_stamp": day_stamp,
            "weather": weather,
            "content": diary_text,
            "author": "llm_autonomous",
        }
        self.diaries.insert(0, entry)
        self.save()
        return entry
