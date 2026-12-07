# -*- coding: utf-8 -*-
"""长任务与 P0 保命 mixin：挖矿/农活启动推进、回家直连、背包清理。"""
from __future__ import annotations

import re
import time
from typing import Any, Dict

from ..executor_v2 import ExecResult
from ..game_clock import clock_minutes, parse_window
from ..rest_client import StardewRestError
from ..schemas_v2 import MacroPlanStep


class ControlTasksMixin:
    def _start_task(self, step: MacroPlanStep) -> bool:
        """从宏步骤 params 启动长任务；只有明确的 mine/farm 才启动。"""
        self._current_step_intent = step.intent_text
        params = step.params if isinstance(step.params, dict) else {}
        mine = params.get("mine")
        leave_intent = any(k in step.intent_text for k in ("离开矿洞", "出矿", "回家", "撤退"))
        if not isinstance(mine, dict) and str(getattr(step.target_hint, "kind", "")) == "mine" and not leave_intent:
            # LLM 只说“去挖矿”时给一个默认 session；它可以在 params.mine 里改。
            mine = {"game_hours": 3.0}
        if isinstance(mine, dict):
            mine = dict(mine)
            if not mine.get("target_floor"):
                m = re.search(r"(?:到|第|下到)\s*(\d{1,3})\s*层", step.intent_text)
                if m:
                    mine["target_floor"] = int(m.group(1))
            if not mine.get("game_hours"):
                win = parse_window(step.stop_condition)
                if win:
                    left = clock_minutes(win[1]) - clock_minutes(self._current_clock_int())
                    mine["game_hours"] = max(0.2, min(6.0, left / 60.0))
                else:
                    mine["game_hours"] = 3.0
            # 长任务也必须先过 WT：感知/四态/动作指导由 WT 给，MineTask 负责落到真实格子。
            wt_guidance = None
            if self.wt is not None:
                try:
                    wt_out, _report, _meta = self._ground_step(step)
                    wt_guidance = wt_out.to_dict()
                    self.live_context.current_activity = self._describe_grounding(wt_out)
                except Exception as exc:  # noqa: BLE001
                    self.last_error = f"WT 接地失败（矿洞任务继续本地执行）：{exc}"
            try:
                from ..mine_task import MineTask

                self.task = MineTask(
                    executor=self.executor,
                    world=self.world,
                    rest=self.rest,
                    target_floor=int(mine.get("target_floor") or 0),
                    target_ores=int(mine.get("target_ores") or 0),
                    game_hours=min(6.0, max(0.5, float(mine.get("game_hours") or 3.0))),
                    progress=self._set_progress,
                    wt_guidance=wt_guidance,
                )
                self._task_stall = 0
                self._task_review_pending = False
                self.live_context.current_activity = f"开始挖矿 session：{self.task.brief()}"
                return True
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"启动 MineTask 失败：{exc}"
                return False
        farm = params.get("farm")
        if isinstance(farm, dict):
            try:
                from ..farm_task import FarmTask

                if self.wt is not None:
                    try:
                        wt_out, _report, _meta = self._ground_step(step)
                        self.live_context.current_activity = self._describe_grounding(wt_out)
                    except Exception as exc:  # noqa: BLE001
                        self.last_error = f"WT 接地失败（农活继续本地执行）：{exc}"
                win = parse_window(step.stop_condition)
                self.task = FarmTask(
                    executor=self.executor,
                    world=self.world,
                    rest=self.rest,
                    plan=farm,
                    progress=self._set_progress,
                    end_clock=int(win[1]) if win else 0,
                )
                self._task_stall = 0
                self._task_review_pending = False
                self.live_context.current_activity = f"开始农活：{self.task.brief()}"
                return True
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"启动 FarmTask 失败：{exc}"
                return False
        if str(params.get("capability") or "") == "facility_batch":
            try:
                from ..tasks.facility_task import FacilityTask

                self.task = FacilityTask(executor=self.executor, world=self.world, rest=self.rest,
                                         action_key=str(params.get("action") or ""),
                                         progress=self._set_progress)
                self._task_stall = 0
                self._task_review_pending = False
                self.live_context.current_activity = "开始设施交互"
                return True
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"启动 FacilityTask 失败：{exc}"
                return False
        machine = params.get("machine")
        if isinstance(machine, dict) or machine is True or str(params.get("capability") or "") == "machine_collect":
            try:
                from ..tasks.machine_task import MachineTask

                machine_item = str(params.get("item") or (machine.get("item") if isinstance(machine, dict) else "") or "")
                self.task = MachineTask(executor=self.executor, world=self.world, rest=self.rest,
                                        progress=self._set_progress,
                                        item=machine_item)
                self._task_stall = 0
                self._task_review_pending = False
                self.live_context.current_activity = "开始收机器产物"
                return True
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"启动 MachineTask 失败：{exc}"
                return False
        return False

    def _step_task(self) -> Dict[str, Any]:
        task = self.task
        if task is None:
            return {"task": "none"}
        try:
            result = task.step()
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"任务执行失败：{exc}"
            result = ExecResult(ok=False, mode="task", message=str(exc), needs_escalation=True,
                                escalation_reason=f"任务异常：{exc}")
        self.last_result = result
        try:
            self._refresh_snapshot(self.rest.state().get("meta") or {})
        except StardewRestError:
            pass
        if result.message:
            self.live_context.current_activity = str(result.message)[:120]
        advanced = bool(result.ok or int(result.steps or 0) > 0)
        self._task_stall = 0 if advanced else self._task_stall + 1
        if not task.done and self._task_stall >= 4:
            task.done = True
            task.stop_reason = task.stop_reason or "连续多次没有进展"
        if task.done:
            brief = task.brief()
            self._last_task_brief = brief
            self._task_review_pending = True
            self.task = None
            if self.active_step is not None:
                self.active_step.status = "completed"
                self._clear_sticky_if_done(self.active_step.intent_text)
                self.active_step = None
            if self.memory is not None:
                try:
                    self.memory.add_event(
                        "task_done",
                        f"{brief.get('kind', 'task')} 结束：{brief.get('stop_reason') or ''}"
                        f"（层数 {brief.get('floors_done', 0)}，矿石 {brief.get('ores_gained', 0)}）",
                        importance=2, clock=self.live_context.clock, location=self.live_context.location,
                    )
                except Exception:  # noqa: BLE001
                    pass
            return {"task": "done", "brief": brief, "result": result.to_dict()}
        return {"task": "running", "brief": task.brief(), "result": result.to_dict()}

    def _cancel_task(self) -> None:
        if self.task is not None:
            self._last_task_brief = {}
            self.task = None
        self._task_review_pending = False
        self._task_stall = 0
        try:
            self.rest.get("/cancel", timeout=3.0)
        except StardewRestError:
            pass

    def _task_brief(self) -> Dict[str, Any]:
        """当前/刚结束的长任务（挖矿/农场）进度，给 LLM 审查用。"""
        task = getattr(self, "task", None)
        if task is not None:
            try:
                return task.brief()
            except Exception:  # noqa: BLE001
                return {}
        return dict(getattr(self, "_last_task_brief", {}) or {})

    def _p0_interrupt(self, reason: str) -> None:
        # 在矿洞里 P0 先让 MineTask 走真实出口；直接取消任务会把人留在矿里，
        # 后续 travel_md 的 leave_mine 又依赖相邻格，容易卡住。
        try:
            task = getattr(self, "task", None)
            if task is not None and callable(getattr(task, "in_mine", None)) and task.in_mine():
                task._leave(ExecResult(mode="p0_leave"))
        except Exception:  # noqa: BLE001
            pass
        self._cancel_task()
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
        self._survival_notice = f"{activity}；这是保命打断，不是正常行动。你当时是什么感受、怕不怕，自己写进 notes/日记。"
        # 救援不走主 LLM/WT，避免“回家睡觉”在白天被升级重规划；由 _p0_step 本地执行。
        self._p0_action = reason
        self.macro = None
        self.macro_queue.clear()
        self.active_step = None
        self.plan_epoch += 1

    def _p0_step(self) -> Dict[str, Any]:
        """P0 本地保命：清界面 → 出矿洞 → 吃回血食物 → 回家睡觉。全程不调主 LLM。"""
        res = ExecResult(mode="p0")
        try:
            meta = self.rest.state().get("meta") or {}
        except StardewRestError as exc:
            return {"p0": self._p0_action, "error": str(exc)}
        menu = meta.get("menu") or {}
        if menu.get("type"):
            return {"p0": self._p0_action, "stuck": True,
                    "reason": "有界面挡着 P0，保留现场交回 UI/LLM",
                    "menu_text": str(menu.get("text") or "")[:4000],
                    "options": list(menu.get("options") or [])[:12]}
        p = meta.get("player") or {}
        loc = str(p.get("location") or "")
        health = int(p.get("health") or 0)
        max_health = max(1, int(p.get("max_health") or 1))
        energy = int(p.get("energy") or 0)
        clock = int((meta.get("game") or {}).get("time") or 600)
        if loc.startswith(("UndergroundMine", "MineShaft")):
            try:
                from ..mine_task import MineTask

                task = MineTask(executor=self.executor, world=self.world, rest=self.rest,
                                target_floor=0, game_hours=0.1, progress=self._set_progress)
                task._leave(res)
            except Exception:  # noqa: BLE001
                try:
                    self.rest.command("leave_mine", {}, timeout=180.0)
                except StardewRestError:
                    pass
            self._refresh_snapshot(meta)
            return {"p0": self._p0_action, "action": "leave_mine", "ok": res.ok}
        food = ""
        for it in (meta.get("inventory") or []):
            try:
                edible = int(it.get("edible") or 0)
            except (TypeError, ValueError):
                edible = 0
            if edible > 0 and int(it.get("count") or 0) > 0:
                food = str(it.get("name") or "")
                break
        if health <= max_health * 0.5 and food:
            try:
                ack = self.rest.command("eat", {"item": food}, timeout=60.0)
            except StardewRestError as exc:
                return {"p0": self._p0_action, "action": "eat", "error": str(exc)}
            self.memory and self.memory.add_event("risk", f"P0 吃 {food} 回血", importance=3,
                                                  clock=self.live_context.clock, location=loc)
            self._refresh_snapshot(meta)
            return {"p0": self._p0_action, "action": "eat", "ok": bool(ack.get("ok"))}
        if loc != "FarmHouse":
            if self.executor is not None:
                self.executor._travel("FarmHouse", res, self._set_progress)
            self._refresh_snapshot(self.rest.state().get("meta") or {})
            return {"p0": self._p0_action, "action": "go_home", "ok": res.ok}
        # 已经在家：睡觉（任何时间都可以睡，第二天恢复）；失败就退避，避免死循环。
        try:
            ack = self.rest.command("sleep", {}, timeout=300.0)
        except StardewRestError as exc:
            ack = {"ok": False, "result": str(exc)}
        self._p0_action = ""
        self._p0_reason = ""
        self._idle_until = time.time() + 30.0
        return {"p0": "sleep", "action": "sleep", "ok": bool(ack.get("ok"))}

    def _execute_home(self, step: MacroPlanStep) -> ExecResult:
        """回家/休息直连：先真实走到 FarmHouse；只有意图明确要睡才 sleep。"""
        res = ExecResult(mode="home")
        try:
            meta = self.rest.state().get("meta") or {}
        except StardewRestError as exc:
            res.message = str(exc)
            return res
        cur = str((meta.get("player") or {}).get("location") or "")
        want_sleep = "睡" in step.intent_text or "上床" in step.intent_text
        need_clear = (any(k in step.intent_text for k in ("清背包", "出货", "卖", "存", "整理"))
                      or int((meta.get("player") or {}).get("used_slots") or 0)
                      >= int((meta.get("player") or {}).get("inventory_slots") or 36) - 2)
        if cur != "FarmHouse":
            if self.executor is None or not self.executor._travel("FarmHouse", res, self._set_progress):
                if not res.message:
                    res.message = f"从 {cur} 回 FarmHouse 失败"
                return res
            res.ok = True
            res.action = "travel_home"
            res.message = "已回到 FarmHouse"
            if want_sleep:
                pass
            elif need_clear:
                self._clear_backpack(res)
                return res
            else:
                return res
        if want_sleep:
            try:
                ack = self.rest.command("sleep", {}, timeout=300.0)
            except StardewRestError as exc:
                res.ok = False
                res.message = str(exc)
                return res
            res.ok = bool(ack.get("ok"))
            res.action = "sleep"
            res.message = str(ack.get("result") or "")[:300]
            return res
        if need_clear:
            self._clear_backpack(res)
            return res
        res.ok = True
        res.action = "arrived_home"
        res.message = "已到家"
        return res

    def _clear_backpack(self, res: ExecResult) -> bool:
        """到家后把非工具物品丢进发货箱；背包满时这是硬前置，不能直接又去挖矿。"""
        try:
            meta = self.rest.state().get("meta") or {}
        except StardewRestError as exc:
            res.message = str(exc)
            return False
        items = []
        for it in (meta.get("inventory") or []):
            if it.get("is_tool"):
                continue
            if int(it.get("count") or 0) <= 0:
                continue
            try:
                category = int(it.get("category") or 0)
                edible = int(it.get("edible") or 0)
            except (TypeError, ValueError):
                category, edible = 0, 0
            if category == -74 or edible > 0:
                continue  # 种子/食物留着，别把口粮和当季种子卖掉
            name = str(it.get("name") or "").strip()
            if name:
                items.append(name)
        if not items:
            res.ok = True
            res.action = "backpack_ok"
            res.message = "背包里没有可出货的东西"
            return True
        if not self.executor._ensure_at_shipping_bin(res, self._set_progress):
            return False
        shipped = 0
        for name in items[:8]:
            try:
                ack = self.rest.command("ship_items", {"item": name}, timeout=120.0)
            except StardewRestError:
                continue
            if ack.get("ok"):
                shipped += 1
        res.ok = shipped > 0
        res.action = "ship_items"
        res.message = f"已把 {shipped} 种非工具物品放进发货箱"
        return res.ok