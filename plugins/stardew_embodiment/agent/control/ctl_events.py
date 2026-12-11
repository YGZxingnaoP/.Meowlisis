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
        """刷新实时快照并在跨天时补写日记。"""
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
        if prev_health > 0 and c.health < prev_health:
            # 刚挨打：矿洞 tick 会临时压到 20ms，尽快拔剑
            self._damage_ts = time.time()
        # 安全室内：单机 FarmHouse；联机时还有自己的小屋与所有队友小屋
        safe_homes = {"FarmHouse"}
        if getattr(self, "mp", None) is not None and self.mp.active:
            if self.mp.home_map:
                safe_homes.add(self.mp.home_map)
            safe_homes.update(str(h.get("map")) for h in self.mp.houses() if h.get("map"))
        knocked = bool(player.get("passed_out")) or (
            prev_health > 0 and prev_max_health > 0 and prev_health < prev_max_health * 0.4
            and c.location in safe_homes and prev_day and c.day_stamp != prev_day)
        if prev_day and c.day_stamp != prev_day:
            try:
                self._night_summary(day_stamp=prev_day, weather=prev_weather,
                                    location=prev_location, clock=prev_clock)
            except Exception as exc:  # noqa: BLE001 - 记录后继续跨天，避免 1-2 秒无限重试
                self.last_error = f"跨天总结异常：{type(exc).__name__}: {exc}"
                self._failed_diary_days.append(prev_day)
            self._on_new_day()
        self._day_stamp = c.day_stamp
        self.ledger.start_day(c.day_stamp)
        self._flush_pending_diaries()
        if not prev_day and self.memory is not None and not getattr(self, "_diary_backfill_done", False):
            self._diary_backfill_done = True
            self._backfill_last_diary()
        if self.memory is not None:
            try:
                self.memory.start_day(c.day_stamp, c.clock, c.location)
            except Exception as exc:  # noqa: BLE001 - 记忆文件损坏必须暴露，但不能卡住跨天
                self.last_error = f"start_day 失败：{type(exc).__name__}: {exc}"
        if knocked:
            text = (f"上一天结束时异常：醒来在{c.location}，前一天最后生命 {prev_health}/{prev_max_health}，"
                    "可能被打晕/晕倒后回到农舍；钱和物品可能已损失。")
            self._knocked_out_notice = text
        if getattr(self, "moments", None) is not None:
            for moment in self.moments.observe_state(meta, day_stamp=c.day_stamp, clock=c.clock, knocked_out=knocked):
                self._emit_moment(moment)
        if self.memory is not None:
            if (int(game.get("time") or 0) >= 2400
                    and getattr(self.memory, "_night_done_day", "") != c.day_stamp
                    and c.day_stamp not in self._failed_diary_days):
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
                except Exception:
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
        except Exception as exc:
            self.last_error = f"补写日记失败：{exc}"

    def _on_new_day(self) -> None:
        """跨天清理计划与任务状态，避免上一天的失败/活动污染新一天。"""
        self._cancel_task()
        self.macro = None
        self.macro_queue.clear()
        self.active_step = None
        self._sticky_user_goal = ""
        self._sticky_user_ts = 0.0
        self._task_review_pending = False
        self._last_task_brief = {}
        self._window_miss_count = 0
        self.last_result = None
        self._recent_activities = []
        self.last_error = ""
        self._wt_reject_streak.clear()
        self._fail_streaks = {}
        self._kind_fail_until = {}
        self._loop_guard_notice = ""
        self._last_escalation = ""
        self._escalate_until = 0.0
        self._idle_until = 0.0
        self._reground_tries = {}
        self._travel_tries.clear()
        self._p0_action = ""
        self._p0_reason = ""
        self._p0_ts = 0.0
        self._budget_sleep_ts = 0.0
        self._budget_waiting_bed = False
        self._current_step_kind = ""
        self._current_step_intent = ""
        self._last_dialogue = ""
        self._dialogue_transcript = []
        self._last_ui = {}
        self._last_ui_actions = []
        mp = getattr(self, "mp", None)
        reset_chat = getattr(mp, "reset_daily_chat", None)
        if callable(reset_chat):
            reset_chat()

    def _emit_moment(self, moment: Dict[str, Any]) -> None:
        if self.memory is not None and getattr(self.memory, "_day_stamp", ""):
            try:
                self.memory.add_event(
                    str(moment.get("kind") or "milestone"),
                    str(moment.get("fact") or "")[:120],
                    importance=3 if moment.get("urgent") else 2,
                    clock=str(moment.get("clock") or self.live_context.clock),
                    location=str(moment.get("location") or self.live_context.location),
                )
            except Exception:
                pass
        if callable(getattr(self, "on_moment_candidate", None)):
            try:
                self.on_moment_candidate(dict(moment))
            except Exception as exc:
                self.last_error = f"重大时刻回调失败：{type(exc).__name__}: {exc}"

    def _poll_events(self) -> None:
        """轮询游戏事件并触发睡前总结（高 tick 频率下最多每秒一次，避免 REST 抢主线程）。"""
        now = time.time()
        if now - float(getattr(self, "_events_ts", 0.0) or 0.0) < 1.0:
            return
        self._events_ts = now
        try:
            events = self.rest.events()
        except StardewRestError as exc:
            self.last_error = f"事件轮询失败：{exc}"
            return
        for ev in events[-20:]:
            key = (ev.get("seq"), ev.get("ts"), ev.get("event"))
            if key in self._seen_event_keys:
                continue
            self._seen_event_keys.add(key)
            self._recent_events.append(ev)
            name = str(ev.get("event") or "")
            if name == "DayEnding":
                self._night_summary()
        self._seen_event_keys = set(list(self._seen_event_keys)[-200:])
        self._recent_events = self._recent_events[-50:]

    def _night_summary(self, day_stamp: Optional[str] = None, weather: Optional[str] = None,
                       location: Optional[str] = None, clock: Optional[str] = None) -> None:
        """睡前调用主 LLM 写日记与摘要。"""
        if self.memory is None:
            return
        if self.llm_chat_fn is None:
            self.last_error = "睡前总结需要主 LLM，但当前未装配"
            return
        day = str(day_stamp or self.live_context.day_stamp)
        w = str(weather if weather is not None else self.live_context.weather)
        loc = str(location if location is not None else self.live_context.location)
        clk = str(clock if clock is not None else self.live_context.clock)
        if day in self.memory.diary_written_days:
            return
        if day in self._failed_diary_days:
            return
        if not self._can_main_llm():
            if day not in self._pending_diary_days:
                self._pending_diary_days.append(day)
            return
        prompt = self.memory.build_night_prompt(day, w, loc, clk)
        approx = (len(prompt[0].get("content") or "") + len(prompt[1].get("content") or "")) // 2
        self.ledger.record_main_llm(approx, 0)
        try:
            out = self.memory.write_night_summary(day, w, loc, clk, self.llm_chat_fn)
        except Exception as exc:  # noqa: BLE001 - 记录失败并当日不再重试，避免无限烧 LLM
            self.last_error = f"睡前总结失败（当日不再重试）：{type(exc).__name__}: {exc}"
            self._failed_diary_days.append(day)
            return
        self.live_context.recent_memory_brief = str(out.get("diary") or "")[:200]
        if day in self._pending_diary_days:
            self._pending_diary_days.remove(day)

    def _flush_pending_diaries(self) -> None:
        """预算恢复后补写此前因预算不足跳过的日记。

        旧实现里 pending 天数会在入口处直接 return，一旦入队就永远写不出来。
        """
        if not self._pending_diary_days:
            return
        for day in list(self._pending_diary_days):
            if self.memory is not None and day in self.memory.diary_written_days:
                self._pending_diary_days.remove(day)
                continue
            if not self._can_main_llm():
                return
            self._night_summary(day_stamp=day, weather="", location="", clock="")

    def maybe_emit_proactive_share(self, kind: str, message: str, force: bool = False) -> bool:
        """按冷却发送主动分享，送出后才计时。"""
        now = time.time()
        cooldown = float(self.config.get("share_cooldown_sec") or 1800)
        if not force and (now - self._last_share_ts < cooldown or kind == self._last_share_kind):
            return False
        self.live_context.pending_share = message
        self.live_context.pending_share_reason = kind
        if callable(self.on_proactive_share):
            self.on_proactive_share(kind, message)
        else:
            self.last_error = f"主动分享回调未装配（kind={kind}），消息未送出"
            return False
        self._last_share_ts = now
        self._last_share_kind = kind
        return True

    def consume_pending_share(self) -> Optional[str]:
        """取走一次可分享的小事。"""
        return self.live_context.consume_pending_share()

    @property
    def recent_memory_brief(self) -> str:
        return self.live_context.recent_memory_brief

    def _record_action_event(self, step: MacroPlanStep, result: ExecResult) -> None:
        """把完成的动作写入当日流水并检测候选重大时刻。"""
        if getattr(self, "moments", None) is not None:
            for moment in self.moments.observe_action(
                step, result,
                location=self.live_context.location,
                day_stamp=self.live_context.day_stamp,
                clock=self.live_context.clock,
            ):
                self._emit_moment(moment)
        if self.memory is None:
            return
        if str(getattr(result, "action", "") or "") == "sleep" and str(getattr(result, "message", "") or "").strip():
            try:
                self.memory.add_night_report(self.live_context.day_stamp, result.message, kind="sleep")
                self.live_context.recent_memory_brief = f"昨夜：{result.message[:300]}"
            except Exception as exc:  # noqa: BLE001 - 记录失败不能打穿动作收尾
                self.last_error = f"写入夜间结算记录失败：{type(exc).__name__}: {exc}"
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
        except Exception:
            pass