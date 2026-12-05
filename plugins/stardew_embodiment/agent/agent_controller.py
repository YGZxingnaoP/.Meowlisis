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

import json
import time
from typing import Any, Callable, Dict, List, Optional

from .game_bridge import SMAPIEventBridge
from .map_manager import EntityManager, MapManager
from .memory_manager import PluginMemoryManager
from .move_decision_service import MoveDecisionService
from .schemas import LiveContextSnapshot, MoveDecisionTask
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

        self.live_context = LiveContextSnapshot()
        self.playing = False
        self.plan_epoch = 0
        self.active_move_task: Optional[Dict[str, Any]] = None
        self.interrupted_task: Optional[Dict[str, Any]] = None
        self._day_events: List[str] = []

        # 完整事件总线：含 4 级中断路由 + 地图切换 + 里程碑完结 + 睡前自动写日记
        self.bridge.on("DayStarted", self.on_day_started)
        self.bridge.on("DayEnding", self.on_day_ending)
        self.bridge.on("MapChanged", self.on_map_changed)
        self.bridge.on("MilestoneReached", self.on_milestone_reached)
        self.bridge.on("TaskCompleted", self.on_task_completed)
        self.bridge.on("CombatAlert", self.on_p0_critical_interrupt)
        self.bridge.on("VitalsCritical", self.on_p0_critical_interrupt)
        self.bridge.on("UserIntent", self.on_p1_user_intent)
        self.bridge.on("EntityMoved", self.on_p3_silent_local_update)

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

    async def on_map_changed(self, event: Dict[str, Any]) -> None:
        loc = str(event.get("map") or self.live_context.location)
        self.map_mgr.map_name = loc
        self.live_context.location = loc
        pos = event.get("player")
        if isinstance(pos, list) and len(pos) == 2:
            self.map_mgr.player_pos = (int(pos[0]), int(pos[1]))

    async def on_day_started(self, event: Dict[str, Any]) -> None:
        self.live_context.day_stamp = str(event.get("day_stamp", self.live_context.day_stamp))
        self.live_context.weather = str(event.get("weather", "晴天"))
        self.live_context.clock = "06:00"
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
        self._day_events.append(f"任务完成：{event.get('task_id')} ({event.get('status')})")
        if self.playing:
            await self.decide_next_semantic_step(focus_goal=self.live_context.current_goal)

    async def on_p0_critical_interrupt(self, event: Dict[str, Any]) -> None:
        """P0 紧急硬打断（濒死/贴脸怪/23:30 晕倒风险）：立即抢占并保留被中断任务上下文。"""
        self.plan_epoch += 1
        if self.active_move_task is not None:
            self.interrupted_task = dict(self.active_move_task)
            self.active_move_task = None
            await self.bridge.send_command("cancel_move", {"reason": "P0_CRITICAL"})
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
        self.plan_epoch += 1
        current_epoch = self.plan_epoch

        # 1. 环境信息链：由 WorldTranslator (1B) + 6 项硬校验压缩环境
        env_json, audit = self.wt_service.translate(
            self.map_mgr, self.ent_mgr, goal=focus_goal, intent_reason=self.live_context.current_thought
        )

        # 2. 主 LLM 结合人格、活跃长期记忆、被中断上下文与精简环境 JSON 决策下一步
        decision = self._ask_main_llm(env_json.to_dict())

        # 若思考期间已被更高优先级事件（如 P0 战斗）抢占，则放弃旧决策
        if current_epoch != self.plan_epoch:
            return {"skipped_stale_epoch": current_epoch, "active_epoch": self.plan_epoch}

        # 第一阶段提交：写入主 LLM 语义想法、目标与心情
        self.live_context.current_goal = decision.get("goal", focus_goal)
        self.live_context.current_activity = decision.get("activity", "执行决策中")
        self.live_context.current_thought = decision.get("thought", self.live_context.current_thought)
        self.live_context.current_mood = decision.get("mood", self.live_context.current_mood)
        self.interrupted_task = None

        # 3. 操作分流：移动/追踪交 MoveDecision；战斗/进食/工具直接走游戏操作接口
        if decision.get("route") == "move_decision":
            task = MoveDecisionTask(**decision["move_task"])
            self.active_move_task = task.to_dict()
            result = self.move_service.execute_task_sync(task, on_progress=self._update_execution_progress)
            self.active_move_task = None
            payload = result.to_dict()
            payload["plan_epoch"] = current_epoch
            await self.bridge.send_command("move_decision_sync", payload)
            return {"audit_ok": audit.valid, "decision": decision, "move_result": payload}

        other_cmd = decision.get("other_action", {"cmd": "idle", "payload": {}})
        ack = await self.bridge.send_command(other_cmd["cmd"], other_cmd.get("payload", {}))
        return {"audit_ok": audit.valid, "decision": decision, "action_ack": ack}

    def _ask_main_llm(self, compact_env: Dict[str, Any]) -> Dict[str, Any]:
        """KV-Cache 友好排版：静态人设/规则固定在 system 前缀，动态环境 JSON 放 user 末尾。"""
        static_system_prefix = (
            "你是星露谷数字人主决策核心（LLM），不是机械任务脚本。\n"
            f"固定人格倾向：{json.dumps(self.memory.traits.to_dict(), ensure_ascii=False)}\n"
            "职责边界：你决定玩法目标（种田/探险/复仇/社交）、战斗/进食/工具与是否授权破障；"
            "寻路移动交 MoveDecision，不逐格输出方向键。严格输出 JSON。"
        )
        if self.llm_chat_fn is not None:
            messages = [
                {"role": "system", "content": static_system_prefix},
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "active_long_term_memory": self.memory.active_long_term(limit=5),
                            "short_term_memory": self.memory.short_term[-5:],
                            "interrupted_task": self.interrupted_task,
                            "world_translator_env": compact_env,
                        },
                        ensure_ascii=False,
                    ),
                },
            ]
            raw = self.llm_chat_fn(messages)
            return json.loads(raw)

        # 未接外部 API 时的本地占位决策
        return {
            "goal": self.live_context.current_goal,
            "activity": "等待外部主 LLM 接入",
            "thought": self.live_context.current_thought,
            "mood": self.live_context.current_mood,
            "route": "other_action",
            "other_action": {"cmd": "wait_event", "payload": {}},
        }
