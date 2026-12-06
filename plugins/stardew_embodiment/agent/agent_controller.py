# -*- coding: utf-8 -*-
"""Stardew v2 语义运行核：主 LLM 宏计划 -> WT v2 四态接地 -> 真实执行器。

设计原则（与 implementation_plan 对齐）：
- 主 LLM 只出"带明确行动指向"的 MacroPlanStep（允许 location_hint=unknown），不编坐标；
- WT v2 负责把每一步接地成真实地图/候选巡检/简单原语；
- 执行器只走 52 个真实 Mod 原语，遇到复杂界面立刻挂起升级主 LLM；
- P0/P1/P2/P3 分级中断 + plan_epoch 乐观锁 + 双阶段快照，保证"说的和做的一致"；
- prompt_hint 走 O(1) 内存快照，零轮询、零阻塞。
"""
from __future__ import annotations

import json
import threading
import time
from typing import Any, Dict, List, Optional

from .executor_v2 import ExecResult, StardewExecutorV2
from .rest_client import StardewRestClient, StardewRestError
from .schemas import LiveContextSnapshot
from .schemas_v2 import (
    MacroPlanResponse,
    MacroPlanStep,
    RawAuditLogger,
    TargetHint,
    parse_strict_macro_response,
)
from .world_data import WorldData
from .world_translator_v2 import WorldTranslatorV2Service

COMPLEX_UI_TOOLS = (
    "choose_dialogue", "say", "buy", "sell", "ship_items", "set_name", "choose_profession",
    "menu_click", "festival", "leave_festival", "fight", "eat",
)


class TokenLedger:
    def __init__(self) -> None:
        self.main_llm_calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.wt_calls = 0
        self.local_primitives = 0
        self.candidate_retries = 0

    def record_main_llm(self, prompt_tokens: int, completion_tokens: int) -> None:
        self.main_llm_calls += 1
        self.prompt_tokens += int(prompt_tokens)
        self.completion_tokens += int(completion_tokens)

    def summary(self) -> Dict[str, int]:
        return {
            "main_llm_calls": self.main_llm_calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "wt_calls": self.wt_calls,
            "local_primitives": self.local_primitives,
            "candidate_retries": self.candidate_retries,
        }


class StardewAgentController:
    def __init__(
        self,
        rest: Optional[StardewRestClient] = None,
        world: Optional[WorldData] = None,
        wt_service: Optional[WorldTranslatorV2Service] = None,
        executor: Optional[StardewExecutorV2] = None,
        memory: Any = None,
        llm_chat_fn: Any = None,
        poll_interval: float = 2.0,
        config: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.rest = rest or StardewRestClient()
        self.world = world
        self.wt = wt_service
        self.executor = executor
        self.memory = memory
        self.llm_chat_fn = llm_chat_fn
        self.poll_interval = max(0.5, float(poll_interval))
        self.config = dict(config or {})

        self.playing = False
        self.live_context = LiveContextSnapshot()
        self.ledger = TokenLedger()
        self.audit = RawAuditLogger()

        self.plan_epoch = 0
        self.macro: Optional[MacroPlanResponse] = None
        self.macro_queue: List[MacroPlanStep] = []
        self.active_step: Optional[MacroPlanStep] = None
        self.last_result: Optional[ExecResult] = None
        self.pending_user_intent: Optional[str] = None
        self.interrupted_task: Optional[Dict[str, Any]] = None
        self.active_ui_state: Optional[Dict[str, Any]] = None
        self.on_proactive_share: Any = None

        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._last_share_ts = 0.0
        self._last_share_kind = ""
        self._day_stamp = ""
        self._recent_events: List[Dict[str, Any]] = []
        self._tick_count = 0
        self.last_error = ""
        # P0 边沿触发 / 界面去重 / 升级冷却（防止每 tick 重复规划、重复点界面）
        self._p0_reason = ""
        self._p0_ts = 0.0
        self._ui_signature = ""
        self._ui_ts = 0.0
        self._escalate_until = 0.0
        self._last_escalation = ""
        self._live_refresh_ts = 0.0

    # ---------------- 生命周期 ----------------
    def start_playing(self, save: Optional[str] = None) -> Dict[str, Any]:
        info: Dict[str, Any] = {"ok": False}
        try:
            if save:
                self.rest.load(save)
            state = self.rest.state()
            info = {"ok": bool(state.get("ready")), "save": state.get("save")}
        except StardewRestError as exc:
            return {"ok": False, "reason": str(exc)}
        self.playing = True
        self.ensure_thread()
        return info

    def stop_playing(self) -> None:
        self.playing = False

    def ensure_thread(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="stardew-embodiment-v2", daemon=True)
            self._thread.start()

    def stop_thread(self) -> None:
        self._stop.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=5.0)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                if self.playing:
                    self.tick()
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"{type(exc).__name__}: {exc}"
            self._stop.wait(self.poll_interval)

    # ---------------- 主循环 ----------------
    def tick(self) -> Dict[str, Any]:
        self._tick_count += 1
        try:
            state = self.rest.state()
        except StardewRestError as exc:
            self.live_context.current_activity = f"游戏未连接：{exc}"
            return {"connected": False, "reason": str(exc)}

        meta = state.get("meta") or {}
        self._refresh_snapshot(meta)
        self._poll_events()
        now = time.time()
        if self.world is not None and now - self._live_refresh_ts > 20.0:
            self._live_refresh_ts = now
            try:
                self.world.update_live(self.rest.npcs_and_pets())
            except Exception:  # noqa: BLE001
                pass

        player = meta.get("player") or {}
        health = int(player.get("health") or 0)
        max_health = max(1, int(player.get("max_health") or 1))
        energy = int(player.get("energy") or 0)
        clock = int((meta.get("game") or {}).get("time") or 0)

        # P0：濒死 / 体力见底 / 宵禁 -> 边沿触发一次硬打断（避免每 tick 重规划）
        p0 = None
        if health <= max_health * 0.25:
            p0 = "health_critical"
        elif energy <= 8:
            p0 = "energy_depleted"
        elif clock >= 2500:
            p0 = "past_midnight"
        if p0:
            now = time.time()
            if p0 != self._p0_reason or now - self._p0_ts > 90.0:
                self._p0_reason = p0
                self._p0_ts = now
                self._p0_interrupt(p0)
            # 不 return：让已经排好的"回家睡觉"救援计划在本轮继续执行
        elif self._p0_reason:
            self._p0_reason = ""
            self._p0_ts = 0.0

        menu = (meta.get("menu") or {})
        if menu.get("type"):
            self.active_ui_state = menu
            return self._handle_ui(menu, meta)
        self.active_ui_state = None
        self._ui_signature = ""

        if self.pending_user_intent:
            intent, self.pending_user_intent = self.pending_user_intent, None
            self._replan(user_intent=intent)
            return {"replan": intent}

        if not self.active_step and not self.macro_queue:
            self._request_macro_plan()

        if not self.active_step and self.macro_queue:
            self.active_step = self.macro_queue.pop(0)
            self.active_step.status = "active"
            self.live_context.current_goal = self.active_step.intent_text

        step = self.active_step
        if not step:
            return {"idle": True}

        result = self._ground_and_execute(step)
        self.last_result = result
        if result.needs_escalation:
            self._escalate(result)
        elif result.ok:
            step.status = "completed"
            self.active_step = None
            self.live_context.current_activity = f"完成：{step.intent_text}"
        else:
            step.status = "escalated"
            self.active_step = None
            self._escalate(result)
        return {"step": step.step_id, "result": result.to_dict()}

    # ---------------- 状态快照 ----------------
    def _refresh_snapshot(self, meta: Dict[str, Any]) -> None:
        game = meta.get("game") or {}
        player = meta.get("player") or {}
        c = self.live_context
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
        if self._day_stamp and c.day_stamp != self._day_stamp:
            self._on_new_day()
        self._day_stamp = c.day_stamp

    def _on_new_day(self) -> None:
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
            self._recent_events.append(ev)
            name = str(ev.get("event") or "")
            data = ev.get("data") or {}
            if name == "DayEnding":
                self.maybe_emit_proactive_share("day_ending", "今天忙完了，准备睡觉")
            elif name in ("LevelUp", "Achievement"):
                self.maybe_emit_proactive_share(name, str(data)[:120])
        self._recent_events = self._recent_events[-50:]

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

    # ---------------- 中断 ----------------
    def _p0_interrupt(self, reason: str) -> None:
        if self.active_step:
            self.interrupted_task = {
                "step": self.active_step.to_dict(),
                "result": (self.last_result.to_dict() if self.last_result else None),
            }
        self.macro_queue.clear()
        self.active_step = None
        try:
            if reason in ("health_critical", "past_midnight"):
                self.rest.get("/cancel", timeout=5.0)
        except StardewRestError:
            pass
        activity = {
            "health_critical": "血量告急，先跑路/补血",
            "energy_depleted": "体力见底，得先休息",
            "past_midnight": "快到晕倒时间，赶紧回家睡觉",
        }.get(reason, reason)
        self.live_context.current_activity = activity
        self.live_context.current_thought = f"P0 打断：{reason}"
        # 救援计划不走主 LLM（P0 优先保命），直接排队"回家睡觉"
        rescue = MacroPlanStep(
            step_id=f"p0_{reason}",
            intent_text="回家睡觉（保命优先）",
            goal_type="return_and_rest",
            target_hint=TargetHint(kind="home", name=None, location_hint="unknown"),
        )
        self.macro = MacroPlanResponse(mode="macro_plan", thought="先保命，回家睡觉", mood="紧张", plan_steps=[rescue])
        self.macro_queue = [rescue]
        self.plan_epoch += 1

    def push_user_suggestion(self, text: str) -> None:
        self.pending_user_intent = str(text or "").strip()

    # ---------------- 主 LLM ----------------
    def _state_brief(self) -> Dict[str, Any]:
        try:
            state = self.rest.state()
        except StardewRestError as exc:
            return {"connected": False, "reason": str(exc)}
        meta = state.get("meta") or {}
        game = meta.get("game") or {}
        player = meta.get("player") or {}
        inventory = [str(i.get("name") or "") for i in (meta.get("inventory") or []) if i.get("name")]
        npcs = [
            {"name": n.get("name"), "map": n.get("map"), "pos": [n.get("x"), n.get("y")]}
            for n in (meta.get("npcs") or [])[:12]
        ]
        pets = [
            {"name": p.get("name"), "map": p.get("map"), "pos": [p.get("x"), p.get("y")]}
            for p in (meta.get("pets") or [])
        ]
        cur = str(player.get("location") or "")
        reach = {}
        if self.world is not None:
            try:
                reach = dict(list(self.world.reachable_maps(cur, 2).items())[:12])
            except Exception:  # noqa: BLE001
                reach = {}
        return {
            "day": f"Y{game.get('year')}-{game.get('season')}-{game.get('day')} {game.get('day_of_week')}",
            "clock": game.get("time"),
            "weather": "rain" if game.get("raining") else ("snow" if game.get("snowing") else "sun"),
            "festival": game.get("festival"),
            "location": cur,
            "pos": [player.get("tile_x"), player.get("tile_y")],
            "energy": player.get("energy"),
            "health": player.get("health"),
            "money": player.get("money"),
            "inventory": inventory[:14],
            "has_rod": player.get("has_rod"),
            "nearby_npcs": npcs,
            "pets": pets,
            "reachable_maps": reach,
            "active_ui": (meta.get("menu") or {}).get("type") or "",
            "plan_progress": [s.intent_text for s in self.macro_queue[:4]],
            "interrupted_task": self.interrupted_task,
        }

    def _request_macro_plan(self, user_intent: Optional[str] = None, reason: str = "") -> None:
        brief = self._state_brief()
        memory_bits = []
        if self.memory is not None:
            try:
                memory_bits = [m.get("content") for m in self.memory.active_long_term(limit=4)]
            except Exception:  # noqa: BLE001
                memory_bits = []
        if self.llm_chat_fn is None:
            self._fallback_macro(brief, user_intent)
            return
        system = (
            "你是星露谷数字人的主决策 LLM。只输出严格 JSON（MacroPlanResponse）："
            '{"mode":"macro_plan|complex_ui_action|wait","thought":"...","mood":"...","plan_steps":['
            '{"step_id":"s1","intent_text":"动词+目标对象+行动意图（如 去找到小猫并摸摸它 / 去河边钓鱼 5 次）",'
            '"goal_type":"location_activity|entity_interaction|area_exploration|return_and_rest",'
            '"target_hint":{"kind":"pet|npc|animal|water_shore|mine|shop|crop|forage|festival|home|exploration",'
            '"name":"实体名或null","location_hint":"unknown 或真实地图名"},'
            '"priority":1,"stop_condition":"action_completed"}]}'
            "规则：最多 5 步；严禁输出网格坐标；不知道在哪就填 location_hint=unknown；"
            "复杂界面（对话选项/商店/取名/节日/战斗）用 mode=complex_ui_action 并在 complex_action 指定 cmd/args；"
            "没想好就 mode=wait。"
        )
        user = {
            "state": brief,
            "memory": memory_bits,
            "user_intent": user_intent or "",
            "interrupt_reason": reason,
            "recent_results": [r for r in [self.last_result.to_dict() if self.last_result else None] if r],
        }
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": json.dumps(user, ensure_ascii=False)}]
        try:
            raw = self.llm_chat_fn(messages)
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"主 LLM 调用失败：{exc}"
            self._fallback_macro(brief, user_intent)
            return
        resp, errors = parse_strict_macro_response(str(raw), audit=self.audit, context_tag="macro_plan")
        approx_prompt = (len(str(system)) + len(json.dumps(user, ensure_ascii=False))) // 2
        self.ledger.record_main_llm(approx_prompt, len(str(raw)) // 2)
        if resp is None:
            self.last_error = f"主 LLM 输出不合规：{errors[:2]}"
            self._fallback_macro(brief, user_intent)
            return
        self._apply_macro(resp)

    def _apply_macro(self, resp: MacroPlanResponse) -> None:
        self.macro = resp
        self.plan_epoch += 1
        self.macro_queue = [s for s in resp.plan_steps if s.status == "pending"]
        self.active_step = None
        self.live_context.current_thought = resp.thought or self.live_context.current_thought
        self.live_context.current_mood = resp.mood or self.live_context.current_mood
        if resp.mode == "wait" or not self.macro_queue:
            self.live_context.current_activity = "暂时没有新计划，先发会儿呆"

    def _fallback_macro(self, brief: Dict[str, Any], user_intent: Optional[str]) -> None:
        """无主 LLM 时的确定性宏计划（仍走真实数据判断，不编坐标、不装真进度）。"""
        cur = str(brief.get("location") or "")
        steps: List[MacroPlanStep] = []
        intent = (user_intent or "").strip()

        def step(i: int, text: str, gtype: str, kind: str, name: Optional[str] = None) -> MacroPlanStep:
            return MacroPlanStep(step_id=f"f{i}", intent_text=text, goal_type=gtype,
                                 target_hint=TargetHint(kind=kind, name=name, location_hint="unknown"))

        if intent:
            lowered = intent.lower()
            if any(k in intent for k in ("猫", "狗", "宠物")):
                steps.append(step(1, "去找到宠物并摸摸它", "entity_interaction", "pet"))
            elif any(k in intent for k in ("钓鱼", "鱼")):
                steps.append(step(1, "去水边钓鱼 5 次", "location_activity", "water_shore"))
            elif any(k in intent for k in ("矿", "下矿")):
                steps.append(step(1, "去矿洞挖矿", "location_activity", "mine"))
            elif any(k in intent for k in ("睡", "回家")):
                steps.append(step(1, "回家睡觉", "return_and_rest", "home"))
            elif any(k in intent for k in ("买", "商店", "种子")):
                steps.append(step(1, "去商店看看", "location_activity", "shop"))
            else:
                steps.append(step(1, f"按主人的意思去做：{intent}", "area_exploration", "exploration"))
            self._apply_macro(MacroPlanResponse(mode="macro_plan", thought=f"主人说：{intent}", mood="听话", plan_steps=steps))
            return

        hour = int(brief.get("clock") or 600) // 100
        energy = int(brief.get("energy") or 0)
        rain = brief.get("weather") == "rain"
        ready = 0
        if self.world is not None:
            try:
                ready = sum(1 for c in self.world.crops(cur) if c["ready"])
            except Exception:  # noqa: BLE001
                ready = 0
        if hour >= 22 or energy <= 20:
            steps.append(step(1, "回家睡觉", "return_and_rest", "home"))
        elif ready > 0:
            steps.append(step(1, "把成熟的作物收掉", "location_activity", "crop"))
            steps.append(step(2, "给还没长好的作物浇水", "location_activity", "crop"))
        elif brief.get("has_rod") and not rain and 6 <= hour <= 19:
            steps.append(step(1, "去水边钓鱼 5 次", "location_activity", "water_shore"))
        elif self.world is not None and self.world.pet():
            steps.append(step(1, "去找到宠物并摸摸它", "entity_interaction", "pet"))
        else:
            steps.append(step(1, "在附近逛逛看看有什么可做的", "area_exploration", "exploration"))
        self._apply_macro(MacroPlanResponse(mode="macro_plan", thought="按真实状态排个简单计划", mood="平静", plan_steps=steps))

    def _replan(self, reason: str = "", user_intent: Optional[str] = None) -> None:
        self.plan_epoch += 1
        self.macro = None
        self.macro_queue.clear()
        self.active_step = None
        self._request_macro_plan(user_intent=user_intent, reason=reason)

    # ---------------- 接地 + 执行 ----------------
    def _ground_and_execute(self, step: MacroPlanStep) -> ExecResult:
        if self.wt is None or self.world is None or self.executor is None:
            return ExecResult(ok=False, needs_escalation=True, escalation_reason="v2 语义链未装配（wt/world/executor 缺失）")
        epoch = self.plan_epoch
        meta = (self.rest.state().get("meta") or {})
        player = meta.get("player") or {}
        game = meta.get("game") or {}
        cur = str(player.get("location") or "")
        pos = (int(player.get("tile_x") or 0), int(player.get("tile_y") or 0))
        tools = [str(i.get("name") or "") for i in (meta.get("inventory") or []) if i.get("name")]
        local_objs: List[Dict[str, Any]] = []
        if self.world is not None:
            try:
                grid_payload = self.world.map_payload(cur) or {}
                for o in (grid_payload.get("objects") or [])[:16]:
                    local_objs.append({
                        "id": f"{str(o.get('name'))}:{int(o.get('x') or 0)}:{int(o.get('y') or 0)}",
                        "type": str(o.get("type") or "object"),
                        "name": str(o.get("name") or ""),
                        "position": [int(o.get("x") or 0), int(o.get("y") or 0)],
                    })
            except Exception:  # noqa: BLE001
                pass
        # /state.meta 的字段真实形状：pets/npcs 用 location + x/y；pets 才是宠物
        local_ents: List[Dict[str, Any]] = []
        for e in (meta.get("pets") or []):
            local_ents.append({"id": f"pet:{e.get('name')}", "kind": "pet", "name": e.get("name"),
                               "position": [e.get("x"), e.get("y")], "map": e.get("location")})
        for e in (meta.get("npcs") or []):
            local_ents.append({"id": f"npc:{e.get('name')}", "kind": "npc", "name": e.get("name"),
                               "position": [e.get("x"), e.get("y")], "map": e.get("location")})
        local_ents = [e for e in local_ents if str(e.get("map") or "") == cur]
        extra = {
            "has_rod": player.get("has_rod"),
            "money": player.get("money"),
            "energy": player.get("energy"),
            "max_energy": player.get("max_energy"),
            "health": player.get("health"),
            "max_health": player.get("max_health"),
            "free_slots": max(0, int(player.get("inventory_slots") or 36) - int(player.get("used_slots") or 0)),
            "is_festival": game.get("festival"),
            "menu": (meta.get("menu") or {}).get("type") or "",
        }
        wt_out, report = self.wt.ground_step(
            step, cur, pos,
            "rain" if game.get("raining") else ("snow" if game.get("snowing") else "sun"),
            int(game.get("time") or 600), tools, local_objs, local_ents, extra,
        )
        self.ledger.wt_calls += 1
        if not report.valid:
            self.audit.record("wt_v2_validate", json.dumps(wt_out.to_dict(), ensure_ascii=False), False, report.errors, step.step_id)
        if epoch != self.plan_epoch:
            return ExecResult(ok=False, mode="stale", message="计划已被更高优先级打断，丢弃旧决策")
        self.live_context.current_activity = self._describe_grounding(wt_out)
        result = self.executor.execute(wt_out, step, on_progress=self._set_progress)
        if wt_out.arrival_action.execution_owner == "local_primitive":
            self.ledger.local_primitives += 1
        if result.searched:
            self.ledger.candidate_retries += max(0, len(result.searched) - 1)
        return result

    def _describe_grounding(self, wt_out: Any) -> str:
        mode = str(wt_out.destination_resolution_mode)
        dest = wt_out.destination.map_name
        prim = wt_out.arrival_action.primitive_cmd
        return {
            "exact_local_entity": f"就在{self.live_context.location}，去{dest}做{prim}",
            "cross_map_known_entity": f"去{dest}做{prim}",
            "search_candidates_unknown_location": f"不确定在哪，先去{dest}找找",
            "escalate_to_main_llm": "这事得我自己想想怎么弄",
        }.get(mode, f"{mode} -> {dest} {prim}")

    def _set_progress(self, text: str) -> None:
        self.live_context.current_activity = str(text)[:120]

    def _handle_ui(self, menu: Dict[str, Any], meta: Dict[str, Any]) -> Dict[str, Any]:
        ui_type = str(menu.get("type") or "")
        self.live_context.current_activity = f"正在处理界面：{ui_type}"
        signature = f"{ui_type}:{json.dumps(menu, ensure_ascii=False, sort_keys=True)[:160]}"
        now = time.time()
        if signature == self._ui_signature and now - self._ui_ts < 5.0:
            return {"ui": ui_type, "waiting": True}
        self._ui_signature = signature
        self._ui_ts = now
        if self.llm_chat_fn is None:
            return {"ui": ui_type, "escalated": False, "reason": "无主 LLM，界面挂起"}
        self._request_macro_plan(reason=f"complex_ui:{ui_type}")
        resp = self.macro
        if resp and resp.mode == "complex_ui_action" and resp.complex_action:
            cmd = str(resp.complex_action.get("cmd") or "")
            args = dict(resp.complex_action.get("args") or {})
            if cmd:
                try:
                    ack = self.rest.command(cmd, args, timeout=120.0)
                except StardewRestError as exc:
                    return {"ui": ui_type, "error": str(exc)}
                self.ledger.local_primitives += 1
                return {"ui": ui_type, "action": cmd, "ack": ack}
        return {"ui": ui_type, "escalated": True, "reason": "主 LLM 未给出界面动作"}

    def _escalate(self, result: ExecResult) -> None:
        key = f"{result.mode}:{result.escalation_reason or result.message}"[:200]
        now = time.time()
        self.live_context.current_activity = f"需要主 LLM 接管：{result.escalation_reason or result.message}"
        if self.llm_chat_fn is None:
            # 没有主 LLM 时不能把同一步无限重跑：清空当前步并冷却，等人工/下次有 LLM 再规划
            self.active_step = None
            self.macro_queue.clear()
            self._escalate_until = now + 30.0
            self._last_escalation = key
            if self.memory is not None:
                try:
                    self.memory.add_short_term(f"执行受阻：{key}"[:200], source="stardew_v2")
                except Exception:  # noqa: BLE001
                    pass
            return
        if key == self._last_escalation and now < self._escalate_until:
            self.active_step = None
            return
        self._last_escalation = key
        self._escalate_until = now + 20.0
        if self.memory is not None:
            try:
                self.memory.add_short_term(f"执行受阻：{key}"[:200], source="stardew_v2")
            except Exception:  # noqa: BLE001
                pass
        self._request_macro_plan(reason=f"escalate:{key}")

    # ---------------- 对外快照 ----------------
    def plan_summary(self) -> str:
        if not self.macro and not self.macro_queue and not self.active_step:
            return ""
        parts = []
        if self.active_step:
            parts.append(f"正在做：{self.active_step.intent_text}")
        if self.macro_queue:
            parts.append("接下来：" + "；".join(s.intent_text for s in self.macro_queue[:3]))
        return " / ".join(parts)

    def snapshot(self) -> Dict[str, Any]:
        return {
            "playing": self.playing,
            "epoch": self.plan_epoch,
            "queue": [s.to_dict() for s in self.macro_queue],
            "active": self.active_step.to_dict() if self.active_step else None,
            "last_result": self.last_result.to_dict() if self.last_result else None,
            "ledger": self.ledger.summary(),
            "live": {
                "clock": self.live_context.clock,
                "location": self.live_context.location,
                "activity": self.live_context.current_activity,
                "goal": self.live_context.current_goal,
                "thought": self.live_context.current_thought,
                "mood": self.live_context.current_mood,
            },
            "last_error": self.last_error,
        }
