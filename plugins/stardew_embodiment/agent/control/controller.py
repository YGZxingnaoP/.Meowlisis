"""StardewAgentController 组合类：tick 主循环 + WT 接地/执行。"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List

from ..executor_v2 import ExecResult
from ..grounding.wt_service import WTError
from ..rest_client import StardewRestError
from ..schemas_v2 import MacroPlanStep

from .ctl_base import ControlBaseMixin, MINE_INTERIOR_RE
from .ctl_events import ControlEventsMixin
from .ctl_planning import ControlPlanningMixin
from .ctl_tasks import ControlTasksMixin
from .ctl_ui import ControlUIMixin

class StardewAgentController(
    ControlPlanningMixin,
    ControlUIMixin,
    ControlTasksMixin,
    ControlEventsMixin,
    ControlBaseMixin,
):
    def tick(self) -> Dict[str, Any]:
        """单次控制循环：UI→P0→长任务→宏计划→WT 接地执行。"""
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
            self.world.update_live(self.rest.npcs_and_pets())

        player = meta.get("player") or {}
        health = int(player.get("health") or 0)
        max_health = max(1, int(player.get("max_health") or 1))
        energy = int(player.get("energy") or 0)
        clock = int((meta.get("game") or {}).get("time") or 0)

        menu = (meta.get("menu") or {})
        if menu.get("type"):
            self.active_ui_state = menu
            if self._p0_action:
                self._p0_deferred = True
            return self._handle_ui(menu, meta)
        self.active_ui_state = None
        self._ui_signature = ""
        self._ui_seq_done = 0
        self._ui_wait_count = 0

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
        elif self._p0_reason:
            self._p0_reason = ""
            self._p0_ts = 0.0

        if self._p0_action:
            return self._p0_step()

        ui_replan = str(getattr(self, "_ui_replan_reason", "") or "")
        if ui_replan:
            self._ui_replan_reason = ""
            self.active_step = None
            self.macro_queue.clear()
            self._replan(reason=ui_replan)
            return {"replan": "ui_dialogue"}

        if self.pending_user_intent:
            intent, self.pending_user_intent = self.pending_user_intent, None
            self._replan(user_intent=intent)
            return {"replan": intent}

        if self.task is not None:
            return self._step_task()

        if self._task_review_pending and not self.active_step and not self.macro_queue:
            self._task_review_pending = False
            self._request_macro_plan(reason="task_review")
            if not self.macro_queue:
                self._idle_until = time.time() + 60.0
                return {"wait": True, "backoff_sec": 60, "after": "task_review"}

        if not self.active_step and not self.macro_queue:
            if time.time() >= getattr(self, "_idle_until", 0.0):
                self._request_macro_plan()
                if self.macro is not None and str(getattr(self.macro, "mode", "")) == "wait":
                    self._idle_until = time.time() + 60.0
                    return {"wait": True, "backoff_sec": 60}

        if not self.active_step and self.macro_queue:
            self.active_step = self.macro_queue.pop(0)
            self.active_step.status = "active"
            self.live_context.current_goal = self.active_step.intent_text
            if not self._step_window_ok(self.active_step):
                reason = f"时间窗已过：{self.active_step.stop_condition}（{self.active_step.intent_text}）"
                self.active_step.status = "escalated"
                step_now, self.active_step = self.active_step, None
                self._escalate(ExecResult(ok=False, needs_escalation=True, escalation_reason=reason))
                return {"skipped": "window", "escalated": True, "step": step_now.step_id}
            if self._start_task(self.active_step):
                return self._step_task()

        step = self.active_step
        if not step:
            return {"idle": True}
        self._current_step_intent = step.intent_text

        result = self._ground_and_execute(step)
        self.last_result = result
        did_action = bool(result.ok and result.action not in ("", "none"))

        tries = getattr(self, "_reground_tries", None)
        if tries is None:
            tries = self._reground_tries = {}

        def _keep_active(reason: str, cap: int) -> bool:
            """同一步不丢，在新位置重新接地；超过 cap 就交主 LLM。"""
            n = int(tries.get(step.step_id, 0))
            if n >= cap:
                return False
            tries[step.step_id] = n + 1
            step.status = "active"
            self.active_step = step
            self.live_context.current_activity = f"{self._pos_str()}，继续：{step.intent_text}"
            self._set_progress(f"{reason}（第 {n + 1} 次），继续这一步")
            return True

        if result.needs_escalation:
            step.status = "escalated"
            self.active_step = None
            self._escalate(result)
        elif did_action:
            step.status = "completed"
            self._clear_sticky_if_done(step.intent_text)
            self.active_step = None
            self.live_context.current_activity = f"完成：{step.intent_text}"
            self._record_action_event(step, result)
        elif result.ok and int(result.steps or 0) > 0:
            if not _keep_active(f"已到 {self._pos_str()}，但没有可执行动作", 2):
                step.status = "escalated"
                self.active_step = None
                result.needs_escalation = True
                if not result.escalation_reason:
                    result.escalation_reason = "到达目的地后仍找不到可执行动作，交主 LLM 决策"
                self._escalate(result)
        else:
            step.status = "escalated"
            self.active_step = None
            if not result.escalation_reason:
                result.escalation_reason = "这一步没有产生任何动作，交主 LLM 重新决策"
            result.needs_escalation = True
            self._escalate(result)
        return {"step": step.step_id, "result": result.to_dict()}

    def _ground_step(self, step: MacroPlanStep):
        """真正调用 WT（模型或确定性），返回 (wt_out, report, meta)。"""
        if self.wt is None or self.world is None:
            raise RuntimeError("WT/world 未装配")
        meta = (self.rest.state().get("meta") or {})
        player = meta.get("player") or {}
        game = meta.get("game") or {}
        cur = str(player.get("location") or "")
        pos = (int(player.get("tile_x") or 0), int(player.get("tile_y") or 0))
        tools = [str(i.get("name") or "") for i in (meta.get("inventory") or []) if i.get("name")]
        local_objs: List[Dict[str, Any]] = []
        if self.world is not None:
            grid_payload = self.world.map_payload(cur) or {}
            for o in (grid_payload.get("objects") or [])[:16]:
                local_objs.append({
                    "id": f"{str(o.get('name'))}:{int(o.get('x') or 0)}:{int(o.get('y') or 0)}",
                    "type": str(o.get("type") or "object"),
                    "name": str(o.get("name") or ""),
                    "position": [int(o.get("x") or 0), int(o.get("y") or 0)],
                })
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
        mine_match = MINE_INTERIOR_RE.search(cur)
        extra["in_mine"] = bool(mine_match)
        extra["mine_level"] = int(mine_match.group(1)) if mine_match else 0
        wt_out, report = self.wt.ground_step(
            step, cur, pos,
            "rain" if game.get("raining") else ("snow" if game.get("snowing") else "sun"),
            int(game.get("time") or 600), tools, local_objs, local_ents, extra,
        )
        self.ledger.wt_calls += 1
        self._last_wt = wt_out.to_dict()
        if not report.valid:
            self.audit.record("wt_v2_validate", json.dumps(wt_out.to_dict(), ensure_ascii=False),
                              False, report.errors, step.step_id)
        return wt_out, report, meta

    def _ground_and_execute(self, step: MacroPlanStep) -> ExecResult:
        """能力分支或 WT 单入口执行当前步骤。"""
        if self.world is None or self.executor is None:
            return ExecResult(ok=False, needs_escalation=True,
                              escalation_reason="语义链未装配（world/executor 缺失）")
        cap = (step.params or {}).get("capability") if isinstance(step.params, dict) else None
        if self.wt is None:
            return ExecResult(ok=False, needs_escalation=True, escalation_reason="WT 未装配，拒绝绕过语义接地执行")
        if cap:
            caps = (self._state_brief().get("capabilities") or [])
            spec = next((c for c in caps if c.get("id") == cap), None)
            if spec and not spec.get("available"):
                return ExecResult(ok=False, needs_escalation=True,
                                  escalation_reason=f"{cap} 前置不足：{spec.get('blocked_reason')}")
            if cap == "upgrade_backpack":
                from ..execution.upgrades import buy_backpack

                res = buy_backpack(self.executor, self.rest, self._set_progress)
                return res
            if cap == "upgrade_tool":
                from ..execution.upgrades import upgrade_tool

                res = upgrade_tool(self.executor, self.rest, str((step.params or {}).get("tool") or ""),
                                    self._set_progress)
                return res
            if cap == "upgrade_house":
                from ..execution.upgrades import upgrade_house

                res = upgrade_house(self.executor, self.rest, self._set_progress)
                return res
            if cap == "furniture_interact":
                name = str((step.params or {}).get("name") or "")
                if "TV" in name.upper() or "电视" in name:
                    intent = str(getattr(step, "intent_text", "") or "")
                    channel = "Fortune" if "运势" in intent else ("Weather" if "天气" in intent else "Program")
                    ack = self.rest.command("watch_tv", {"channel": channel}, timeout=300.0)
                    return ExecResult(mode="furniture", action="watch_tv", ok=bool(ack.get("ok")),
                                      message=str(ack.get("result") or "")[:800])
                brief = self._state_brief()
                target = next((f for f in (brief.get("furniture") or [])
                               if f.get("name") == name), None)
                if target is None:
                    return ExecResult(ok=False, needs_escalation=True,
                                      escalation_reason=f"当前地图找不到家具 {name}")
                res = ExecResult(mode="furniture")
                self.executor.interact_at((int(target["x"]), int(target["y"])), res, self._set_progress)
                return res
            if cap == "event_skip":
                ack = self.rest.command("skip_event", {}, timeout=120.0)
                return ExecResult(mode="event_skip", action="skip_event", ok=bool(ack.get("ok")),
                                  message=str(ack.get("result") or "")[:300])
            if cap == "festival_join":
                ack = self.rest.command("festival", {"action": "enter"}, timeout=600.0)
                res = ExecResult(mode="festival", action="festival_enter", ok=bool(ack.get("ok")),
                                 message=str(ack.get("result") or "")[:300])
                res.needs_escalation = True
                res.escalation_reason = res.message or "节日界面由主 LLM/UI 处理"
                return res
            if cap == "ship_all":
                moved = ExecResult(mode="ship_all")
                if not self.executor._ensure_at_shipping_bin(moved, self._set_progress):
                    return ExecResult(ok=False, needs_escalation=True,
                                      escalation_reason=moved.message or "走不到农场发货箱")
                meta_now = self.rest.state().get("meta") or {}
                names = [str(i.get("name")) for i in (meta_now.get("inventory") or [])
                         if not i.get("is_tool") and int(i.get("count") or 0) > 0]
                if not names:
                    return ExecResult(ok=False, needs_escalation=True,
                                      escalation_reason="背包里没有可出货的非工具物品")
                failed = []
                for name in names:
                    a = self.executor._command("ship_items", {"item": name}, timeout=300.0)
                    if not a.get("ok"):
                        failed.append(f"{name}:{str(a.get('result') or a.get('error') or '')[:80]}")
                if failed:
                    return ExecResult(ok=False, mode="ship_all", action="ship_items", needs_escalation=True,
                                      escalation_reason="部分物品未能放进发货箱：" + "；".join(failed)[:600])
                return ExecResult(ok=True, mode="ship_all", action="ship_items",
                                  message=f"已把 {len(names)} 种非工具物品放进发货箱")
            if cap == "sell_items":
                from ..execution.economy import sell_item

                params = step.params or {}
                raw_items = params.get("items")
                if isinstance(raw_items, list):
                    wanted = [str(x) for x in raw_items if str(x).strip()]
                else:
                    one = str(params.get("item") or "").strip()
                    wanted = [one] if one else []
                if not wanted:
                    return ExecResult(ok=False, needs_escalation=True,
                                      escalation_reason="sell_items 缺少 item/items")
                menu = (self.rest.state().get("meta") or {}).get("menu") or {}
                if menu.get("type") != "ShopMenu":
                    return ExecResult(ok=False, needs_escalation=True,
                                      escalation_reason="当前不在 ShopMenu，无法出售；请先规划去商店或改为 ship_all")
                messages = []
                failed = []
                for name in wanted:
                    r = sell_item(self.executor, self.rest, name, self._set_progress)
                    if r.ok:
                        messages.append(str(r.message or "")[:120])
                    else:
                        failed.append(str(r.message or name)[:120])
                if failed:
                    return ExecResult(ok=False, mode="sell_items", action="sell_items", needs_escalation=True,
                                      escalation_reason="出售失败：" + "；".join(failed)[:600])
                return ExecResult(ok=True, mode="sell_items", action="sell_items",
                                  message="；".join(messages)[:800])
            if cap == "place_item":
                from ..execution.place import place_item

                tile = (step.params or {}).get("tile")
                target = (int(tile[0]), int(tile[1])) if isinstance(tile, (list, tuple)) and len(tile) >= 2 else None
                return place_item(self.executor, self.rest,
                                  str((step.params or {}).get("item") or ""), target, self._set_progress)
            if cap == "buy_animal":
                from ..execution.economy import buy_animal

                return buy_animal(self.executor, self.rest,
                                  str((step.params or {}).get("animal") or ""), self._set_progress)
            if cap == "machine_collect" and self.executor is not None:
                from ..tasks.machine_task import MachineTask

                task = MachineTask(executor=self.executor, world=self.world, rest=self.rest,
                                   progress=self._set_progress,
                                   item=str((step.params or {}).get("item") or ""))
                res = task.step()
                return res
        epoch = self.plan_epoch
        try:
            wt_out, report, meta = self._ground_step(step)
        except WTError as exc:
            detail = "；".join(getattr(exc, "errors", [])[:4]) or str(exc)
            self.audit.record("wt_v3_reject", str(exc), False, getattr(exc, "errors", [str(exc)]), step.step_id)
            return ExecResult(ok=False, mode="wt_reject", needs_escalation=True,
                              escalation_reason=f"WT 拒收：{detail}")
        if epoch != self.plan_epoch:
            return ExecResult(ok=False, mode="stale", message="计划已被更高优先级打断，丢弃旧决策")
        if not report.valid:
            detail = "；".join(str(e) for e in report.errors[:4])
            return ExecResult(ok=False, mode="wt_invalid", needs_escalation=True,
                              escalation_reason=f"WT 校验失败：{detail}")
        self.live_context.current_activity = self._describe_grounding(wt_out)
        result = self.executor.execute(wt_out, step, on_progress=self._set_progress)
        if wt_out.arrival_action.execution_owner == "local_primitive" and result.ok:
            self.ledger.local_primitives += 1
        if result.searched:
            self.ledger.candidate_retries += max(0, len(result.searched) - 1)
        return result