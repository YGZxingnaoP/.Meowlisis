# -*- coding: utf-8 -*-
"""
AgentController: 主 LLM 高层语义决策编排器（事件回调驱动，无高频轮询）
四条链路：
1. 环境信息链: SMAPI → MapManager/EntityManager → WorldTranslator(1B+6项校验) → JSON → 主 LLM
2. 操作执行链: 主 LLM → MoveDecision(A*+2D模型) → SMAPI
3. 其他操作链: 主 LLM → 进食/攻击/防御/换工具/睡觉 → SMAPI
4. 事件反馈链: SMAPI 推送 TaskCompleted / CombatAlert / DayStarted → 唤醒下一轮决策
"""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import time
from typing import Any, Callable, Dict, List, Optional

from .game_bridge import SMAPIEventBridge
from .game_knowledge import evaluate_curfew_and_vitals, lookup_npc_hint, parse_clock_int
from .map_manager import EntityManager, MapManager
from .memory_manager import PluginMemoryManager
from .move_decision_service import MoveDecisionService
from .schemas import DynamicEntity, LiveContextSnapshot, MoveDecisionTask
from .world_translator_service import WorldTranslatorService


# 仅高情绪/里程碑事件允许触发主动分享，日常浇水/走路/挖矿绝不刷屏打扰用户
SHAREABLE_MILESTONES = {
    "revenge_completed",
    "passed_out",
    "rare_loot",
    "npc_milestone",
    "first_harvest",
    "daily_diary_written",
}


class StardewAgentController:
    def __init__(
        self,
        bridge: SMAPIEventBridge,
        map_mgr: MapManager,
        ent_mgr: EntityManager,
        wt_service: WorldTranslatorService,
        move_service: MoveDecisionService,
        memory: PluginMemoryManager,
        llm_chat_fn: Optional[Callable[[List[Dict[str, str]]], str]] = None,
        on_proactive_share: Optional[Callable[[str, str], None]] = None,
        min_share_interval_sec: float = 900.0,
    ) -> None:
        self.bridge = bridge
        self.map_mgr = map_mgr
        self.ent_mgr = ent_mgr
        self.wt_service = wt_service
        self.move_service = move_service
        self.memory = memory
        self.llm_chat_fn = llm_chat_fn
        self.on_proactive_share = on_proactive_share
        self.min_share_interval_sec = min_share_interval_sec
        self._last_share_ts = 0.0

        self.active_travel: Optional[Dict[str, Any]] = None
        self.active_ui_state: Optional[Dict[str, Any]] = None
        self._dialogue_buffer: List[str] = []
        self._weekday: int = 4  # 1=Mon..7=Sun，DayStarted/TimeChanged 时实时校准
        self._soft_curfew_warned = False

        self.live_context = LiveContextSnapshot()
        self.playing = False
        self.connected = False
        self.save_name = ""
        self.plan_epoch = 0
        self.active_move_task: Optional[Dict[str, Any]] = None
        self.interrupted_task: Optional[Dict[str, Any]] = None
        self._day_events: List[str] = []

        # 完整事件总线：4 级中断 + 跨图接力 + 对话/菜单状态机 + 动作回执 + 宵禁守护 + 睡前日记
        self.bridge.on("DayStarted", self.on_day_started)
        self.bridge.on("DayEnding", self.on_day_ending)
        self.bridge.on("TimeChanged", self.on_time_changed)
        self.bridge.on("MapChanged", self.on_map_changed)
        self.bridge.on("DialogueOpened", self.on_dialogue_opened)
        self.bridge.on("MenuOpened", self.on_menu_opened)
        self.bridge.on("ActionResult", self.on_action_result)
        self.bridge.on("MilestoneReached", self.on_milestone_reached)
        self.bridge.on("TaskCompleted", self.on_task_completed)
        self.bridge.on("CombatAlert", self.on_p0_critical_interrupt)
        self.bridge.on("VitalsCritical", self.on_p0_critical_interrupt)
        self.bridge.on("UserIntent", self.on_p1_user_intent)
        self.bridge.on("EntityMoved", self.on_p3_silent_local_update)
        self.bridge.on("StateSnapshot", self.on_state_snapshot)
        self.bridge.on("PlayerMoved", self.on_player_moved)
        self.bridge.on("SaveLoaded", self.on_save_loaded)

    async def on_state_snapshot(self, event: Dict[str, Any]) -> None:
        """把 /state 的真实 meta 映射到内存快照；所有字段都来自游戏，不猜。"""
        state = event.get("state") or {}
        meta = state.get("meta") or {}
        game = meta.get("game") or {}
        player = meta.get("player") or {}
        if not state.get("ready"):
            self.connected = False
            return

        self.connected = True
        self.save_name = str(state.get("save") or self.save_name)
        year = int(game.get("year") or 0)
        season = str(game.get("season") or "")
        day = int(game.get("day") or 0)
        if year and season and day:
            self.live_context.day_stamp = f"Y{year}-{season}-{day:02d}"
        self.live_context.clock = _clock_text(int(game.get("time") or 0))
        self.live_context.weather = _weather_text(game)
        self._weekday = _weekday_number(str(game.get("day_of_week") or ""))
        self.live_context.energy = int(player.get("energy") or 0)
        self.live_context.max_energy = int(player.get("max_energy") or 0)
        self.live_context.health = int(player.get("health") or 0)
        self.live_context.max_health = int(player.get("max_health") or 0)
        self.live_context.money = int(player.get("money") or 0)

        location = str(player.get("location") or "")
        if location:
            self.live_context.location = location
            self.map_mgr.map_name = location
            if self.live_context.current_activity in ("", "尚未连接 8766"):
                self.live_context.current_activity = f"在 {location}"
        px, py = int(player.get("tile_x") or 0), int(player.get("tile_y") or 0)
        self.map_mgr.player_pos = (px, py)
        width = int(player.get("map_width") or 0)
        height = int(player.get("map_height") or 0)
        loaded = self.map_mgr.ensure_map(location) if location else False
        if not loaded and width > 0 and height > 0:
            if (self.map_mgr.width, self.map_mgr.height) != (width, height):
                self.map_mgr.resize(width, height)

        # 动态实体：同名实体稳定 ID，位置每轮更新
        seen = set()
        for npc in list(meta.get("npcs") or []):
            name = str(npc.get("name") or "")
            if not name:
                continue
            eid = "npc:" + name
            seen.add(eid)
            self.ent_mgr.update_entity(
                DynamicEntity(
                    id=eid,
                    kind="monster" if npc.get("monster") else "npc",
                    name=str(npc.get("display") or name),
                    position=(int(npc.get("x") or 0), int(npc.get("y") or 0)),
                    state="hostile" if npc.get("monster") else "wandering",
                    interactable=True,
                    hostile=bool(npc.get("monster")),
                )
            )
        for npc in list(meta.get("animals") or []) + list(meta.get("pets") or []):
            name = str(npc.get("name") or "")
            if not name:
                continue
            if npc.get("location") and str(npc.get("location")) != location:
                continue
            eid = "animal:" + name
            seen.add(eid)
            self.ent_mgr.update_entity(
                DynamicEntity(
                    id=eid,
                    kind="animal",
                    name=str(npc.get("display") or name),
                    position=(int(npc.get("x") or 0), int(npc.get("y") or 0)),
                    state="wandering",
                    interactable=True,
                    hostile=False,
                )
            )
        for eid in list(self.ent_mgr.entities):
            if eid not in seen:
                self.ent_mgr.remove_entity(eid)

        # 当前界面：只在真实打开时写入；不要用旧 UI 状态假装还在菜单
        menu = meta.get("menu") or {}
        menu_type = str(menu.get("type") or "")
        if menu_type:
            self.active_ui_state = {
                "ui": menu_type,
                "text": str(menu.get("text") or ""),
                "choices": list(menu.get("options") or menu.get("choices") or []),
                "is_question": bool(menu.get("is_question")),
            }
        elif self.active_ui_state is not None:
            self.active_ui_state = None

    async def on_save_loaded(self, event: Dict[str, Any]) -> None:
        save = str(event.get("save") or "")
        if save:
            self.save_name = save
        if self.playing and self.connected:
            await self.decide_next_semantic_step("save_loaded")

    async def on_player_moved(self, event: Dict[str, Any]) -> None:
        pos = event.get("position") or []
        if isinstance(pos, list) and len(pos) == 2:
            self.map_mgr.player_pos = (int(pos[0]), int(pos[1]))
        if self.active_travel is not None:
            self.live_context.current_activity = (
                f"跨图赶路去 {self.active_travel.get('destination', '')}（当前 {self.live_context.location}）"
            )

    def maybe_emit_proactive_share(self, kind: str, message: str, force: bool = False) -> bool:
        """
        主动分享门控（抗刷屏）：
        - 仅允许 SHAREABLE_MILESTONES 类型的高光/情绪事件通过；
        - 强制 15 分钟真实冷却（passed_out 晕倒等强情绪可 force 豁免）；
        - 若 Meowlisis 挂载了主动发言通道则直接推送，否则写入一次性 pending_share 待下次闲聊自然顺口分享。
        """
        if not self.playing or kind not in SHAREABLE_MILESTONES:
            return False
        now = time.time()
        if not force and (now - self._last_share_ts) < self.min_share_interval_sec:
            return False
        self._last_share_ts = now
        if self.on_proactive_share is not None:
            self.on_proactive_share(kind, message)
            return True
        self.live_context.pending_share = message
        self.live_context.pending_share_reason = kind
        return True

    async def start_multi_map_travel(
        self,
        destination: str,
        reason: str = "",
        final_focus_goal: str = "",
    ) -> Dict[str, Any]:
        """跨图入口：直接使用游戏 Mod 的真实 travel_to（真实 warps/门/矿洞梯子）。"""
        norm_dest = str(destination or "").strip()
        if not norm_dest:
            return {"ok": False, "reason": "empty_destination"}
        if norm_dest == self.live_context.location:
            return {"ok": True, "already_there": True, "destination": norm_dest}

        # 跨图交给游戏内 Mod 的真实 travel_to：warps/门/矿洞梯子全部由游戏数据决定。
        self.active_travel = None
        self.live_context.current_activity = f"前往 {norm_dest}"
        ack = await self.bridge.send_command("travel_to", {"location": norm_dest})
        ok = bool(ack.get("ok"))
        if ok:
            self.live_context.current_activity = f"已到达 {norm_dest}"
        return {"ok": ok, "destination": norm_dest, "ack": ack}

    async def on_map_changed(self, event: Dict[str, Any]) -> None:
        loc = str(event.get("map") or self.live_context.location or "")
        if not loc:
            return
        self.map_mgr.map_name = loc
        self.live_context.location = loc
        pos = event.get("player")
        if isinstance(pos, list) and len(pos) == 2:
            self.map_mgr.player_pos = (int(pos[0]), int(pos[1]))
        self._day_events.append(f"到达 {loc}")

    async def on_time_changed(self, event: Dict[str, Any]) -> None:
        """SMAPI 每 10 分钟推送一次时间/体能：执行 22:30 软提醒与 23:30 P0 强制自动回家防晕倒。"""
        if "clock" in event:
            self.live_context.clock = str(event["clock"])
        if "weekday" in event:
            self._weekday = int(event["weekday"])
        if "energy" in event:
            self.live_context.energy = int(event["energy"])
        if "health" in event:
            self.live_context.health = int(event["health"])

        guard = evaluate_curfew_and_vitals(
            clock_int=parse_clock_int(self.live_context.clock),
            energy=self.live_context.energy,
            max_energy=self.live_context.max_energy,
            health=self.live_context.health,
            max_health=self.live_context.max_health,
            current_map=self.live_context.location,
        )
        travel_dest = str((self.active_travel or {}).get("destination") or "")
        if guard["level"] == "P0_CURFEW" and travel_dest != "FarmHouse":
            self.plan_epoch += 1
            self.active_move_task = None
            await self.bridge.cancel_async()
            self.live_context.current_mood = "着急赶路"
            self.live_context.current_thought = "都 23:30 了，再不回农舍睡觉就要在外面晕倒扣钱啦！"
            self._day_events.append("[P0宵禁] 23:30 自动启动跨图回家睡觉")
            await self.start_multi_map_travel("FarmHouse", reason="防晕倒回家睡觉", final_focus_goal="sleep_in_bed")
        elif guard["level"] == "SOFT_CURFEW" and not self._soft_curfew_warned:
            self._soft_curfew_warned = True
            self.memory.add_short_term("已经 22:30，手头忙完准备回农舍睡觉", source="knowledge_guard")

    async def on_dialogue_opened(self, event: Dict[str, Any]) -> None:
        """
        NPC 对话状态机（极致省 Token）：
        - 纯翻页无选项：本地静默缓存文本并自动翻页（0 主 LLM Token）；
        - 出现回答选项或整段说完：拼接完整对话一次性唤醒主 LLM 选选项并沉淀社交记忆！
        """
        speaker = str(event.get("speaker") or "村民")
        text = str(event.get("text") or "").strip()
        choices = list(event.get("choices") or [])
        has_more = bool(event.get("has_more_pages", False))
        if text:
            self._dialogue_buffer.append(text)

        if not choices and has_more:
            await self.bridge.send_command("dialogue", {})
            return

        full_text = " ".join(self._dialogue_buffer).strip()
        self._dialogue_buffer.clear()
        self.active_ui_state = {
            "ui": "dialogue",
            "speaker": speaker,
            "full_text": full_text,
            "choices": choices,
        }
        self._day_events.append(f"与 {speaker} 对话：「{full_text[:40]}」")
        self.memory.add_short_term(f"刚和 {speaker} 聊了：{full_text[:60]}", source="npc_dialogue")
        if self.playing:
            await self.decide_next_semantic_step(focus_goal=f"respond_dialogue:{speaker}")

    async def on_menu_opened(self, event: Dict[str, Any]) -> None:
        """商店 / 出货箱 / 储物箱菜单事件：结构化交给主 LLM 决定买/卖/存什么，绝不交给小模型。"""
        menu_type = str(event.get("menu_type") or "ShopMenu")
        self.active_ui_state = {
            "ui": menu_type,
            "shop_items": list(event.get("shop_items") or [])[:20],
            "inventory": list(event.get("inventory") or [])[:24],
            "money": int(event.get("money", self.live_context.money)),
        }
        self.live_context.current_activity = f"正在查看 {menu_type} 界面做决定"
        if self.playing:
            await self.decide_next_semantic_step(focus_goal=f"handle_menu:{menu_type}")

    async def on_action_result(self, event: Dict[str, Any]) -> None:
        """动作执行回执校验：核实挥工具/买卖/对话是否真正生效，防止空气挥锄或菜单卡死。"""
        cmd = str(event.get("cmd") or "unknown")
        ok = bool(event.get("ok", True))
        if "energy" in event:
            self.live_context.energy = int(event["energy"])
        if "health" in event:
            self.live_context.health = int(event["health"])
        if cmd in ("close_menu", "choose_dialogue", "finish_dialogue"):
            self.active_ui_state = None
        # 这些动作会真实改变地图；不刷新的话 A*/模型会继续把已砍掉的树当成墙。
        if ok and cmd in (
            "use_tool", "clear_area", "till_area", "plant_seeds", "water_crops",
            "harvest_crops", "place_item", "craft", "tidy_backpack",
        ):
            try:
                await asyncio.to_thread(self.map_mgr.reload_current)
            except Exception:
                pass
        if not ok:
            err = str(event.get("error_reason") or "action_failed")
            self.memory.add_short_term(f"动作 {cmd} 失败：{err}", source="action_feedback")
            self._day_events.append(f"[执行失败] {cmd}: {err}")
            if self.playing:
                await self.decide_next_semantic_step(focus_goal=f"recover_action_failure:{cmd}:{err}")

    async def on_day_started(self, event: Dict[str, Any]) -> None:
        self.live_context.day_stamp = str(event.get("day_stamp", self.live_context.day_stamp))
        self.live_context.weather = str(event.get("weather", "晴天"))
        self.live_context.clock = "06:00"
        if "weekday" in event:
            self._weekday = int(event["weekday"])
        self._soft_curfew_warned = False
        self.active_travel = None
        self.active_ui_state = None
        self._dialogue_buffer.clear()
        self._day_events = [f"新的一天开始：{self.live_context.day_stamp} ({self.live_context.weather})"]
        await self.decide_next_semantic_step(focus_goal="daily_planning")

    async def on_milestone_reached(self, event: Dict[str, Any]) -> None:
        """里程碑/复仇达成：自动将对应长期执念标记 resolved，并评估是否主动向用户报喜。"""
        kind = str(event.get("kind") or "milestone")
        summary = str(event.get("summary") or "完成了一件有意思的事")
        mem_id = event.get("resolve_memory_id")
        self._day_events.append(f"[高光] {summary}")
        if mem_id:
            self.memory.resolve_long_term(str(mem_id), self.live_context.day_stamp, summary)
        else:
            self.memory.add_long_term(self.live_context.day_stamp, "milestone", summary, emotion="开心")
        self.live_context.recent_memory_brief = f"{self.live_context.day_stamp}：{summary}"
        self.maybe_emit_proactive_share(kind, summary, force=(kind in ("passed_out", "revenge_completed")))

    async def on_day_ending(self, event: Dict[str, Any]) -> None:
        """睡前事件闭环：主 LLM 自主撰写第一人称日记（存插件独立目录），并刷新短期记忆摘要。"""
        if self.llm_chat_fn is not None and self._day_events:
            entry = self.memory.write_daily_diary_with_llm(
                day_stamp=self.live_context.day_stamp,
                weather=self.live_context.weather,
                day_events=self._day_events,
                llm_chat_fn=self.llm_chat_fn,
            )
            brief = entry["content"][:48] + ("..." if len(entry["content"]) > 48 else "")
            self.live_context.recent_memory_brief = f"{entry['day_stamp']}日记：{brief}"
            if any("[高光]" in e or "[P0中断]" in e for e in self._day_events):
                self.maybe_emit_proactive_share(
                    "daily_diary_written",
                    f"刚在星露谷睡前写完 {entry['day_stamp']} 的日记：{brief}",
                )

    async def on_task_completed(self, event: Dict[str, Any]) -> None:
        # P2 唤醒 + 乐观锁校验：丢弃过时 plan_epoch 的延迟回调，防止想法与操作错位
        evt_epoch = event.get("plan_epoch")
        if evt_epoch is not None and int(evt_epoch) < self.plan_epoch:
            return
        self.active_move_task = None
        # 若仍在跨图接力中等待 MapChanged，不提前唤醒主 LLM
        if self.active_travel is not None:
            return
        self._day_events.append(f"任务完成：{event.get('task_id')} ({event.get('status')})")
        if self.playing:
            await self.decide_next_semantic_step(focus_goal=self.live_context.current_goal)

    async def on_p0_critical_interrupt(self, event: Dict[str, Any]) -> None:
        """P0 紧急硬打断（濒死/贴脸怪/23:30 晕倒风险）：立即抢占并保留被中断任务上下文。"""
        self.plan_epoch += 1
        self.active_travel = None
        if self.active_move_task is not None:
            self.interrupted_task = dict(self.active_move_task)
            self.active_move_task = None
            await self.bridge.cancel_async()
        reason = str(event.get("entity_name") or event.get("reason") or "紧急状况")
        self.live_context.current_mood = "警觉紧绷"
        self.live_context.current_thought = f"遇到紧急状况（{reason}），先看血量和食物决定应对还是撤退。"
        self._day_events.append(f"[P0中断] {reason}")
        if event.get("passed_out"):
            note = f"在 {self.live_context.location} 被 {reason} 放倒晕过去了，下次一定要找回场子！"
            self.memory.add_long_term(self.live_context.day_stamp, "grudge", note, emotion="不甘心")
            self.live_context.recent_memory_brief = f"{self.live_context.day_stamp}：{note}"
            self.maybe_emit_proactive_share("passed_out", note, force=True)
            return
        await self.decide_next_semantic_step(focus_goal=f"critical_response:{reason}")

    async def on_p1_user_intent(self, event: Dict[str, Any]) -> None:
        """P1 软中断：接收主链路对话中玩家给出的建议，记入短期记忆由数字人自主权衡。"""
        text = str(event.get("text", "")).strip()
        if not text:
            return
        self.memory.add_short_term(f"主人建议：{text}", source="meowlisis_chat")
        self.live_context.current_thought = f"刚听到主人说「{text}」，等眼前这一步忙完我就调整安排。"

    async def on_p3_silent_local_update(self, event: Dict[str, Any]) -> None:
        """P3 静默消化：NPC/怪物小幅移动由本地 MoveDecision 重规划，不唤醒主 LLM 烧 Token。"""
        eid = str(event.get("id") or "")
        if self.active_move_task and self.active_move_task.get("target", {}).get("id") == eid:
            self.live_context.current_activity = f"持续追踪动态目标 {eid}（本地局部重规划中）"

    def _update_execution_progress(self, progress_text: str) -> None:
        """双阶段快照提交：MoveDecision 只更新活动进度，绝不覆盖主 LLM 写好的想法与心情。"""
        self.live_context.current_activity = progress_text

    async def decide_next_semantic_step(self, focus_goal: str) -> Dict[str, Any]:
        if not self.playing:
            return {"skipped": "not_playing"}
        if self.llm_chat_fn is None:
            return {"skipped": "not_playing_or_no_llm"}
        if not self.connected:
            return {"skipped": "game_not_connected"}

        self.plan_epoch += 1
        current_epoch = self.plan_epoch

        # 1. 环境信息链：由 WorldTranslator + 硬校验压缩真实环境（处于对话/菜单时跳过冗余扫图）
        if self.active_ui_state is not None:
            compact_env: Dict[str, Any] = {
                "map": self.live_context.location,
                "ui_mode": True,
                "ui": self.active_ui_state,
            }
            audit_ok = True
        else:
            env_json, audit = await asyncio.to_thread(
                self.wt_service.translate,
                self.map_mgr,
                self.ent_mgr,
                focus_goal,
                self.live_context.current_thought,
            )
            compact_env = env_json.to_dict()
            audit_ok = audit.valid

        # NPC 线索：没有真实日程数据时不猜，交给主 LLM/游戏实际判断
        npc_hint = None
        if "find_" in focus_goal.lower():
            npc_name = focus_goal.split("find_", 1)[-1]
            npc_hint = lookup_npc_hint(npc_name, self.live_context.weather, parse_clock_int(self.live_context.clock))

        # 2. 主 LLM 决策
        decision = await self._ask_main_llm(compact_env, npc_hint=npc_hint)

        # 若思考期间已被更高优先级事件（如 P0 战斗/宵禁）抢占，则放弃旧决策
        if current_epoch != self.plan_epoch:
            return {"skipped_stale_epoch": current_epoch, "active_epoch": self.plan_epoch}

        route = str(decision.get("route") or "wait")
        self.live_context.current_goal = str(decision.get("goal") or focus_goal)
        self.live_context.current_activity = str(decision.get("activity") or "执行决策中")
        self.live_context.current_thought = str(decision.get("thought") or self.live_context.current_thought)
        self.live_context.current_mood = str(decision.get("mood") or self.live_context.current_mood)
        self.interrupted_task = None

        if route == "wait":
            return {"audit_ok": audit_ok, "decision": decision, "skipped": "decision_wait"}

        # 3. 跨图：直接交给游戏 Mod 的真实 travel_to（真实 warps/门/矿洞梯子）
        if route == "travel_to":
            dest = str(decision.get("destination") or "").strip()
            if not dest:
                return {"audit_ok": audit_ok, "decision": decision, "dropped": "empty_destination"}
            self.active_travel = None
            self.live_context.current_activity = f"准备前往 {dest}"
            ack = await self.bridge.send_command("travel_to", {"location": dest})
            ok = bool(ack.get("ok"))
            if ok:
                self.live_context.current_activity = f"已到达 {dest}"
            else:
                self.memory.add_short_term(
                    f"前往 {dest} 失败：{ack.get('result') or ack.get('reason') or 'unknown'}",
                    source="game",
                )
            return {"audit_ok": audit_ok, "decision": decision, "travel_result": ack}

        # 4. 单图移动/追踪：MoveDecision 计算真实地图路径，Mod 执行，不本地传送
        if route == "move_decision":
            try:
                task = self._normalize_move_task(decision.get("move_task") or {})
                if task is None:
                    return {
                        "audit_ok": audit_ok,
                        "decision": decision,
                        "dropped": "bad_move_task",
                        "error": "move_task 缺少可定位的目标（target_id/id/position）",
                    }
            except Exception as exc:  # noqa: BLE001
                return {"audit_ok": audit_ok, "decision": decision, "dropped": "bad_move_task", "error": str(exc)}
            self.active_move_task = task.to_dict()
            try:
                result = await self.move_service.execute_task(
                    task, bridge=self.bridge, on_progress=self._update_execution_progress
                )
            finally:
                self.active_move_task = None
            payload = result.to_dict()
            payload["plan_epoch"] = current_epoch
            if result.status != "completed":
                self.memory.add_short_term(
                    f"移动失败：{result.failure_reason or 'unknown'}（目标 {task.task_id}）", source="game"
                )
            return {"audit_ok": audit_ok, "decision": decision, "move_result": payload}

        # 5. 其他动作：吃/战斗/换工具/对话/买卖等，仍然走 Mod 的 52 个工具
        other = decision.get("other_action") or {}
        if not isinstance(other, dict):
            other = {}
        if not other.get("cmd"):
            # 主 LLM 也常写扁平结构 {"route":"other_action","action":"sleep"}；
            # 兼容它，但不能把未知 action 当命令执行。
            flat_cmd = str(decision.get("action") or decision.get("cmd") or "").strip()
            if flat_cmd:
                other = {"cmd": flat_cmd, "payload": decision.get("payload") or {}}
        cmd = str(other.get("cmd") or "").strip()
        if not cmd or cmd in ("idle", "wait_event"):
            return {"audit_ok": audit_ok, "decision": decision, "skipped": "no_action"}
        ack = await self.bridge.send_command(cmd, dict(other.get("payload") or {}))
        return {"audit_ok": audit_ok, "decision": decision, "action_ack": ack}

    def _normalize_move_task(self, raw: Dict[str, Any]) -> Optional[MoveDecisionTask]:
        """把主 LLM 常见的几种 move_task 写法统一成 MoveDecisionTask。

        LLM 不一定严格按训练 schema 输出；它可能写 target_id/action=interact，
        这里用真实 MapManager/EntityManager 回填坐标，不能直接丢任务。
        """
        if not isinstance(raw, dict):
            return None
        if all(k in raw for k in ("task_id", "action", "target", "interaction", "path_policy")):
            if raw.get("action") in ("move_to", "track_entity"):
                return MoveDecisionTask(**raw)
        target = raw.get("target") if isinstance(raw.get("target"), dict) else {}
        tid = str(raw.get("target_id") or target.get("id") or raw.get("id") or "")
        pos = target.get("position") or raw.get("position")
        kind = str(target.get("type") or raw.get("type") or "")
        name = str(target.get("name") or raw.get("name") or "")
        obj = self.map_mgr.objects.get(tid) if tid else None
        ent = self.ent_mgr.entities.get(tid) if tid else None
        if obj is not None:
            pos = list(obj.position)
            kind, name = "object", obj.name
        elif ent is not None:
            pos = list(ent.position)
            kind, name = "entity", ent.name
        if tid.startswith("npc:") or tid.startswith("animal:"):
            kind = "entity"
        if not (isinstance(pos, (list, tuple)) and len(pos) == 2):
            return None
        act = str(raw.get("action") or "move_to").lower()
        interaction_raw = raw.get("interaction") if isinstance(raw.get("interaction"), dict) else {}
        authorized = bool(interaction_raw.get("authorized")) or act in ("interact", "use_tool", "talk", "attack", "harvest")
        input_kind = str(interaction_raw.get("input") or ("left_click" if authorized else ""))
        tool = str(interaction_raw.get("tool") or raw.get("tool") or "")
        path_policy = raw.get("path_policy") if isinstance(raw.get("path_policy"), dict) else {}
        return MoveDecisionTask(
            task_id=str(raw.get("task_id") or f"move_{int(time.time() * 1000)}"),
            action="track_entity" if kind == "entity" else "move_to",
            target={"type": kind or "object", "id": tid, "name": name, "position": [int(pos[0]), int(pos[1])]},
            interaction={"authorized": authorized, "input": input_kind, "tool": tool},
            path_policy={
                "allow_destroy_obstacles": bool(path_policy.get("allow_destroy_obstacles", False)),
                "max_break_cost": int(path_policy.get("max_break_cost", 3)),
            },
        )

    async def _ask_main_llm(
        self,
        compact_env: Dict[str, Any],
        npc_hint: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """KV-Cache 友好排版：静态人设/规则固定在 system 前缀，动态环境/UI 放 user 末尾。"""
        static_system_prefix = (
            "你是星露谷数字人主决策核心（LLM），不是机械任务脚本。\n"
            f"固定人格倾向：{json.dumps(self.memory.traits.to_dict(), ensure_ascii=False)}\n"
            "路由规则（严格输出 JSON）：\n"
            "1) 跨地图前往其他区域（如 Mine/Town/SeedShop/Beach/FarmHouse）-> route='travel_to'，填 destination；\n"
            "2) 当前地图内走到物体或追踪 NPC/怪物并授权点击 -> route='move_decision'，填 move_task；\n"
            "   move_task 必须严格是：{\"task_id\":\"str\",\"action\":\"move_to|track_entity\","
            "\"target\":{\"type\":\"object|entity\",\"id\":\"真实ID\",\"name\":\"名字\",\"position\":[x,y]},"
            "\"interaction\":{\"authorized\":true|false,\"input\":\"left_click|use_tool\",\"tool\":\"\"},"
            "\"path_policy\":{\"allow_destroy_obstacles\":false,\"max_break_cost\":3}}\n"
            "   不要写 target_id/reason/action=interact 这类自定义字段；交互对象也用 move_to + authorized=true。\n"
            "3) 对话选项(choose_dialogue)、买卖(buy_item/sell_item/ship_item)、吃食物/换工具/战斗 -> route='other_action'。"
        )
        if self.llm_chat_fn is not None:
            messages = [
                {"role": "system", "content": static_system_prefix},
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "clock": self.live_context.clock,
                            "weekday": self._weekday,
                            "location": self.live_context.location,
                            "active_long_term_memory": self.memory.active_long_term(limit=5),
                            "short_term_memory": self.memory.short_term[-5:],
                            "interrupted_task": self.interrupted_task,
                            "active_ui_state": self.active_ui_state,
                            "npc_schedule_hint": npc_hint,
                            "world_translator_env": compact_env,
                        },
                        ensure_ascii=False,
                    ),
                },
            ]
            raw = self.llm_chat_fn(messages)
            if inspect.isawaitable(raw):
                raw = await raw
            parsed = _extract_json(raw)
            if parsed is None:
                self.memory.add_short_term("主 LLM 返回的不是合法 JSON，本轮不行动", source="llm")
                return {
                    "goal": self.live_context.current_goal,
                    "activity": "等主 LLM 重新组织语言",
                    "thought": self.live_context.current_thought,
                    "mood": self.live_context.current_mood,
                    "route": "wait",
                }
            return parsed

        # 没有主 LLM 时绝不假装决策；等待外部注入
        return {
            "goal": self.live_context.current_goal,
            "activity": "等待主 LLM 接入",
            "thought": self.live_context.current_thought,
            "mood": self.live_context.current_mood,
            "route": "wait",
            "other_action": {"cmd": "wait", "payload": {"reason": "no_main_llm"}},
        }


def _extract_json(text: Any) -> Optional[Dict[str, Any]]:
    raw = str(text or "")
    raw = re.sub(r"<think>[\s\S]*?</think>", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"</?think>", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"```[a-zA-Z]*", "", raw).replace("```", "")
    start = raw.find("{")
    while start >= 0:
        depth = 0
        in_string = False
        escape = False
        for i in range(start, len(raw)):
            ch = raw[i]
            if in_string:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
                continue
            if ch == '"':
                in_string = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        value = json.loads(raw[start : i + 1])
                        return value if isinstance(value, dict) else None
                    except Exception:  # noqa: BLE001
                        break
        start = raw.find("{", start + 1)
    return None


def _clock_text(value: int) -> str:
    value = int(value or 0)
    return f"{value // 100:02d}:{value % 100:02d}"


def _weekday_number(name: str) -> int:
    return {"Mon": 1, "Tue": 2, "Wed": 3, "Thu": 4, "Fri": 5, "Sat": 6, "Sun": 7}.get(
        str(name or "")[:3], 1
    )


def _weather_text(game: Dict[str, Any]) -> str:
    if game.get("raining"):
        return "雨天"
    if game.get("snowing"):
        return "雪天"
    return "晴天"
