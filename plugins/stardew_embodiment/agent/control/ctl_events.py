# -*- coding: utf-8 -*-
"""事件/记忆 mixin：快照刷新、新的一天、事件轮询、睡前总结、主动分享、动作记忆。"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, Optional

from ..executor_v2 import ExecResult
from ..rest_client import StardewRestError
from ..schemas_v2 import MacroPlanStep


class ControlEventsMixin:
    def _refresh_snapshot(self, meta: Dict[str, Any]) -> None:
        game = meta.get("game") or {}
        player = meta.get("player") or {}
        c = self.live_context
        prev_day = str(self._day_stamp or "")
        prev_weather = c.weather
        prev_location = c.location
        prev_clock = c.clock
        prev_health = int(c.health or 0)
        prev_max_health = int(c.max_health or 0)
        c.day_stamp = f"Y{game.get('year', 1)}-{game.get('season', '')}-{int(game.get('day') or 0):02d}"
        t = int(game.get("time") or 0)
        c.clock = f"{t // 100:02d}:{t % 100:02d}"
        c.weather = "雨天" if game.get("raining") else ("雪天" if game.get("snowing") else "晴天")
        c.location = str(player.get("location") or "")
        c.energy = int(player.get("energy") or 0)
        c.max_energy = int(player.get("max_energy") or 0)
        c.health = int(player.get("health") or 0)
        c.max_health = int(player.get("max_health") or 0)
        c.money = int(player.get("money") or 0)
        knocked = bool(player.get("passed_out")) or (
            prev_health > 0 and prev_max_health > 0 and prev_health < prev_max_health * 0.4
            and "FarmHouse" in c.location and prev_day and c.day_stamp != prev_day)
        if prev_day and c.day_stamp != prev_day:
            # 只给事实，不替角色写记忆/日记；由主 LLM 自己决定怎么写。
            # 睡觉跨天后 time 已经是 06:00，不能再等 >=2400；这里补写“上一天”的日记。
            self._night_summary(day_stamp=prev_day, weather=prev_weather,
                                location=prev_location, clock=prev_clock)
            self._on_new_day()
        self._day_stamp = c.day_stamp
        if not prev_day and self.memory is not None and not getattr(self, "_diary_backfill_done", False):
            self._diary_backfill_done = True
            self._backfill_last_diary()
        if self.memory is not None:
            try:
                self.memory.start_day(c.day_stamp, c.clock, c.location)
            except Exception:  # noqa: BLE001
                pass
            if knocked:
                text = (f"上一天结束时异常：醒来在{c.location}，前一天最后生命 {prev_health}/{prev_max_health}，"
                        "可能被打晕/晕倒后回到农舍；钱和物品可能已损失。")
                self._knocked_out_notice = text
            if int(game.get("time") or 0) >= 2400 and getattr(self.memory, "_night_done_day", "") != c.day_stamp:
                self._night_summary()

    def _backfill_last_diary(self) -> None:
        """会话重启后，若上一天有事件日志但没有日记，补写一次。"""
        if self.memory is None:
            return
        try:
            root = Path(getattr(self.memory, "root", "")) / "days"
            if not root.exists():
                return
            current = str(self.live_context.day_stamp or "")
            files = sorted((p for p in root.glob("*.jsonl") if p.stem != current),
                           key=lambda p: p.stat().st_mtime)
            if not files:
                return
            path = files[-1]
            day = path.stem
            if any(str(d.get("day_stamp")) == day for d in (self.memory.diaries or [])):
                return
            events = []
            for line in path.read_text(encoding="utf-8").splitlines()[-40:]:
                try:
                    row = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                text = str(row.get("text") or "").strip()
                if text:
                    events.append({"text": text, "kind": row.get("kind") or "event"})
            if not events:
                return
            old = self.memory._today_events
            self.memory._today_events = events
            self._night_summary(day_stamp=day, weather="", location="重启前最后一天", clock="")
            self.memory._today_events = old
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"补写日记失败：{exc}"

    def _on_new_day(self) -> None:
        self._cancel_task()
        self.macro = None
        self.macro_queue.clear()
        self.active_step = None
        self.maybe_emit_proactive_share("day_started", f"新的一天开始了（{self._day_stamp}）")

    def _poll_events(self) -> None:
        try:
            events = self.rest.events()
        except StardewRestError:
            return
        for ev in events[-20:]:
            key = (ev.get("seq"), ev.get("ts"), ev.get("event"))
            if key in self._seen_event_keys:
                continue
            self._seen_event_keys.add(key)
            self._recent_events.append(ev)
            name = str(ev.get("event") or "")
            data = ev.get("data") or {}
            if name == "DayEnding":
                self.maybe_emit_proactive_share("day_ending", "今天忙完了，准备睡觉")
                self._night_summary()
            elif name in ("LevelUp", "Achievement"):
                text = f"{name}: {str(data)[:100]}"
                self.maybe_emit_proactive_share(name, str(data)[:120])
                if self.memory is not None:
                    try:
                        self.memory.add_event(name, text, importance=3,
                                              clock=self.live_context.clock, location=self.live_context.location)
                    except Exception:  # noqa: BLE001
                        pass
        self._seen_event_keys = set(list(self._seen_event_keys)[-200:])
        self._recent_events = self._recent_events[-50:]

    def _night_summary(self, day_stamp: Optional[str] = None, weather: Optional[str] = None,
                       location: Optional[str] = None, clock: Optional[str] = None) -> None:
        if self.memory is None:
            return
        if not self._can_main_llm():
            return
        day = str(day_stamp or self.live_context.day_stamp)
        w = str(weather if weather is not None else self.live_context.weather)
        loc = str(location if location is not None else self.live_context.location)
        clk = str(clock if clock is not None else self.live_context.clock)
        try:
            prompt = self.memory.build_night_prompt(day, w, loc, clk)
            approx = (len(prompt[0].get("content") or "") + len(prompt[1].get("content") or "")) // 2
            before = self.ledger.main_llm_calls
            out = self.memory.write_night_summary(day, w, loc, clk, self.llm_chat_fn)
            if self.llm_chat_fn is not None and self.ledger.main_llm_calls == before:
                self.ledger.record_main_llm(approx, max(1, len(str(out.get("diary") or "")) // 2))
            self.live_context.recent_memory_brief = str(out.get("diary") or "")[:200]
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"睡前总结失败：{exc}"

    def maybe_emit_proactive_share(self, kind: str, message: str, force: bool = False) -> bool:
        now = time.time()
        cooldown = float(self.config.get("share_cooldown_sec") or 1800)
        if not force and (now - self._last_share_ts < cooldown or kind == self._last_share_kind):
            return False
        self._last_share_ts = now
        self._last_share_kind = kind
        self.live_context.pending_share = message
        self.live_context.pending_share_reason = kind
        if callable(self.on_proactive_share):
            try:
                self.on_proactive_share(kind, message)
            except Exception:  # noqa: BLE001
                pass
        return True

    def consume_pending_share(self) -> Optional[str]:
        return self.live_context.consume_pending_share()

    @property
    def recent_memory_brief(self) -> str:
        return self.live_context.recent_memory_brief

    def _record_action_event(self, step: MacroPlanStep, result: ExecResult) -> None:
        if self.memory is None:
            return
        kind = str(getattr(step.target_hint, "kind", "") or "")
        category = "event"
        importance = 1
        if kind in ("npc", "pet", "animal"):
            category, importance = "npc", 2
        elif kind in ("mine", "crop", "water_shore"):
            category, importance = "save", 1
        elif kind == "home":
            category, importance = "routine", 1
        try:
            self.memory.add_event(
                category,
                f"{step.intent_text}：{(result.message or result.action or '')[:60]}",
                importance=importance,
                clock=self.live_context.clock,
                location=self.live_context.location,
            )
        except Exception:  # noqa: BLE001
            pass