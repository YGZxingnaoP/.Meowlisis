# -*- coding: utf-8 -*-
"""StardewAgentController 组合类：tick 主循环 + WT 接地/执行。"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List

from ..executor_v2 import ExecResult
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

        # 界面优先：即使 P0 正在救援，也不能绕开 Dialogue/LevelUp，
        # 否则会被 P0 的“保留现场”卡成永久 can_move=false。
        menu = (meta.get("menu") or {})
        if menu.get("type"):
            if self._p0_action:
                self._p0_action = ""
            self.active_ui_state = menu
            return self._handle_ui(menu, meta)
        self.active_ui_state = None
        self._ui_signature = ""
        self._ui_seq_done = 0
        self._ui_wait_count = 0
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

        # 长任务（挖矿/农场）优先推进；循环内不调主 LLM。
        if self.task is not None:
            return self._step_task()

        if self._task_review_pending and not self.active_step and not self.macro_queue:
            self._task_review_pending = False
            self._request_macro_plan(reason="task_review")
            if not self.macro_queue:
                self._idle_until = time.time() + 60.0
                return {"wait": True, "backoff_sec": 60, "after": "task_review"}

        if not self.active_step and not self.macro_queue:
            # 空闲退避：LLM 说 wait 之后 60 秒内不再追问，避免白烧钱和"看起来卡住"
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
                self.active_step.status = "skipped"
                self.active_step = None
                return {"skipped": "window"}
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

    def _pet_interact(self, step: MacroPlanStep) -> ExecResult:
        """宠物直接按实时坐标处理；已摸过就明确返回，不再让 LLM 反复找。"""
        res = ExecResult(mode="pet")
        try:
            meta = self.rest.state().get("meta") or {}
        except StardewRestError as exc:
            res.message = str(exc)
            return res
        name = str(getattr(step.target_hint, "name", "") or "")
        pets = list(meta.get("pets") or [])
        pet = next((p for p in pets if not name or name in str(p.get("name") or "")
                    or name in str(p.get("display") or "")), None)
        if pet is None:
            res.needs_escalation = True
            res.escalation_reason = f"当前状态里找不到宠物 {name or ''}".strip()
            return res
        if pet.get("petted_today"):
            res.ok = True
            res.action = "pet_already"
            res.message = f"{pet.get('display') or pet.get('name')} 今天已经摸过了，换别的互动"
            return res
        loc = str(pet.get("location") or pet.get("map") or "")
        if loc and loc != str((meta.get("player") or {}).get("location") or ""):
            if not self.executor._travel(loc, res, self._set_progress):
                return res
            try:
                meta = self.rest.state().get("meta") or {}
            except StardewRestError:
                pass
            pets = list(meta.get("pets") or [])
            pet = next((p for p in pets if not name or name in str(p.get("name") or "")
                        or name in str(p.get("display") or "")), pet)
        try:
            x, y = int(pet.get("x")), int(pet.get("y"))
        except (TypeError, ValueError):
            res.needs_escalation = True
            res.escalation_reason = f"宠物 {name} 没有实时坐标"
            return res
        self.executor.interact_at((x, y), res, self._set_progress)
        if not res.action:
            res.action = "pet_animal"
        return res

    def _ground_and_execute(self, step: MacroPlanStep) -> ExecResult:
        if self.world is None or self.executor is None:
            return ExecResult(ok=False, needs_escalation=True, escalation_reason="v2 语义链未装配（world/executor 缺失）")
        cap = (step.params or {}).get("capability") if isinstance(step.params, dict) else None
        if str(getattr(step.target_hint, "kind", "")) == "pet":
            return self._pet_interact(step)
        if self.wt is None and not cap and str(getattr(step.target_hint, "kind", "")) != "home" \
                and str(step.goal_type) != "return_and_rest":
            return ExecResult(ok=False, needs_escalation=True, escalation_reason="v2 语义链未装配（wt 缺失）")
        if (str(getattr(step.target_hint, "kind", "")) == "home" or str(step.goal_type) == "return_and_rest") and not cap:
            return self._execute_home(step)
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
            if cap == "tool_call":
                tool = str((step.params or {}).get("tool") or "").strip()
                args = dict((step.params or {}).get("args") or {})
                if not tool:
                    return ExecResult(ok=False, needs_escalation=True, escalation_reason="tool_call 缺少 tool")
                try:
                    from ..interactions.registry import get_tool

                    if get_tool(tool) is None:
                        return ExecResult(ok=False, needs_escalation=True,
                                          escalation_reason=f"tool_call 未注册工具：{tool}")
                except Exception:  # noqa: BLE001
                    pass
                ack = self.rest.command(tool, args, timeout=300.0)
                return ExecResult(mode="tool_call", action=tool, ok=bool(ack.get("ok")),
                                  message=str(ack.get("result") or "")[:500])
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
                results = []
                ok_any = False
                for name in names:
                    a = self.executor._command("ship_items", {"item": name}, timeout=300.0)
                    ok_any = ok_any or bool(a.get("ok"))
                    results.append(f"{name}:{str(a.get('result') or '')[:80]}")
                return ExecResult(mode="ship_all", action="ship_items", ok=ok_any,
                                  message="；".join(results)[:1000] or "背包里没有可出货的非工具物品")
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
                messages = []
                ok_any = False
                try:
                    menu = (self.rest.state().get("meta") or {}).get("menu") or {}
                except StardewRestError:
                    menu = {}
                if menu.get("type") == "ShopMenu":
                    for name in wanted:
                        r = sell_item(self.executor, self.rest, name, self._set_progress)
                        ok_any = ok_any or bool(r.ok)
                        messages.append(str(r.message or "")[:120])
                else:
                    # 不在商店：先真正走到农场发货箱，再逐个 ship_items；
                    # 绝不再用 raw rest.command 让 Mod 内部寻路。
                    moved = ExecResult(mode="sell_items")
                    if not self.executor._ensure_at_shipping_bin(moved, self._set_progress):
                        return ExecResult(ok=False, needs_escalation=True,
                                          escalation_reason=moved.message or "走不到农场发货箱")
                    for name in wanted:
                        a = self.executor._command("ship_items", {"item": name}, timeout=300.0)
                        ok_any = ok_any or bool(a.get("ok"))
                        messages.append(str(a.get("result") or "")[:120])
                return ExecResult(mode="sell_items", action="sell_items", ok=ok_any,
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
        upgrade = (step.params or {}).get("upgrade") if isinstance(step.params, dict) else None
        if upgrade == "backpack":
            from ..execution.upgrades import buy_backpack

            return buy_backpack(self.executor, self.rest, self._set_progress)
        if upgrade == "tool":
            from ..execution.upgrades import upgrade_tool

            return upgrade_tool(self.executor, self.rest, str((step.params or {}).get("tool") or ""),
                                self._set_progress)
        if upgrade == "house":
            from ..execution.upgrades import upgrade_house

            return upgrade_house(self.executor, self.rest, self._set_progress)
        if isinstance(step.params, dict) and isinstance(step.params.get("interact_tile"), dict):
            spec = step.params["interact_tile"]
            res = ExecResult(mode="interact_tile")
            try:
                x, y = int(spec.get("x")), int(spec.get("y"))
            except (TypeError, ValueError):
                res.message = "interact_tile 缺少有效 x/y"
                return res
            if self.executor is None:
                res.message = "executor 未装配"
                return res
            self.executor.interact_at((x, y), res, self._set_progress)
            return res
        epoch = self.plan_epoch
        wt_out, report, meta = self._ground_step(step)
        if epoch != self.plan_epoch:
            return ExecResult(ok=False, mode="stale", message="计划已被更高优先级打断，丢弃旧决策")
        self.live_context.current_activity = self._describe_grounding(wt_out)
        result = self.executor.execute(wt_out, step, on_progress=self._set_progress)
        if not report.valid:
            detail = "；".join(str(e) for e in report.errors[:3])
            result.needs_escalation = True
            result.escalation_reason = (
                f"{result.escalation_reason}；" if result.escalation_reason else ""
            ) + f"WT 输出未通过校验：{detail}"
        if wt_out.arrival_action.execution_owner == "local_primitive" and result.ok:
            self.ledger.local_primitives += 1
        if result.searched:
            self.ledger.candidate_retries += max(0, len(result.searched) - 1)
        return result