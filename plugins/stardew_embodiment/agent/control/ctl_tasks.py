"""长任务与 P0 保命 mixin：挖矿/农活启动推进、回家直连、背包清理。"""
from __future__ import annotations

import re
import time
from typing import Any, Dict

from ..executor_v2 import ExecResult
from ..game_clock import clock_minutes, parse_window
from ..grounding.wt_service import WTError
from ..rest_client import StardewRestError
from ..schemas_v2 import MacroPlanStep
from .ctl_base import MINE_INTERIOR_RE

class ControlTasksMixin:
    def _task_rejected(self, step: MacroPlanStep, reason: str) -> str:
        """WT 拒收/合法升级：清步并交主 LLM，禁止继续落回 _ground_and_execute。"""
        self.last_error = reason
        step.status = "escalated"
        self.active_step = None
        self._escalate(ExecResult(ok=False, needs_escalation=True, escalation_reason=reason))
        return "escalated"

    def _start_task(self, step: MacroPlanStep) -> str:
        """从宏步骤 params 启动长任务；返回 started / skipped / escalated。"""
        self._current_step_intent = step.intent_text
        params = step.params if isinstance(step.params, dict) else {}
        mine = params.get("mine")
        kind = str(getattr(step.target_hint, "kind", "") or "")
        existing_cap = str(params.get("capability") or "").strip()
        # capability 直接走 run_service，绝不能再被下面的“kind=mine → 启动 MineTask”分支截走；
        # 否则 fight/leave_mine 这类能力会带着 kind='mine' 被送进 WT，触发 clear_area 拒收循环。
        if existing_cap and existing_cap != "facility_batch":
            return "skipped"
        leave_intent = any(k in step.intent_text for k in ("离开矿洞", "出矿", "回地面", "出洞", "撤退"))
        in_mine = bool(MINE_INTERIOR_RE.search(str(self.live_context.location or "")))
        if in_mine and "回家" in step.intent_text:
            leave_intent = True
        # 已有 capability 不覆盖；kind=home 保留 executor._travel 的“先出矿再回家睡觉”完整链路，
        # 其它“人在矿洞 + 想回地面”的意图（含 exploration）才改派 leave_mine。
        if leave_intent and not existing_cap and kind != "home" and (kind == "mine" or in_mine):
            step.params = dict(params, capability="leave_mine")
            return "skipped"
        if not isinstance(mine, dict) and str(getattr(step.target_hint, "kind", "")) == "mine" and not leave_intent:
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
            if self.wt is None:
                raise RuntimeError("MineTask 启动前 WT 未装配")
            try:
                wt_out, _report, _meta = self._ground_step(step)
            except WTError as exc:
                return self._task_rejected(step, f"WT 拒收，无法启动挖矿：{exc}")
            if wt_out.destination_resolution_mode == "escalate_to_main_llm" or wt_out.needs_escalation.get("required"):
                return self._task_rejected(step, f"WT 判定挖矿需升级：{wt_out.arrival_action.escalation_reason}")
            from ..mine_task import MineTask

            self.task = MineTask(
                executor=self.executor,
                world=self.world,
                rest=self.rest,
                target_floor=int(mine.get("target_floor") or 0),
                target_ores=int(mine.get("target_ores") or 0),
                game_hours=min(6.0, max(0.5, float(mine.get("game_hours") or 3.0))),
                progress=self._set_progress,
                wt_guidance=wt_out.to_dict(),
                should_stop=lambda: not self.playing,
            )
            self._task_stall = 0
            self._task_review_pending = False
            self.live_context.current_activity = f"开始挖矿 session：{self.task.brief()}"
            return "started"
        farm = params.get("farm")
        if isinstance(farm, dict):
            if self.wt is None:
                raise RuntimeError("FarmTask 启动前 WT 未装配")
            try:
                wt_out, _report, _meta = self._ground_step(step)
            except WTError as exc:
                return self._task_rejected(step, f"WT 拒收，无法启动农活：{exc}")
            if wt_out.destination_resolution_mode == "escalate_to_main_llm" or wt_out.needs_escalation.get("required"):
                return self._task_rejected(step, f"WT 判定农活需升级：{wt_out.arrival_action.escalation_reason}")
            from ..farm_task import FarmTask

            win = parse_window(step.stop_condition)
            self.task = FarmTask(
                executor=self.executor,
                world=self.world,
                rest=self.rest,
                plan=farm,
                progress=self._set_progress,
                end_clock=int(win[1]) if win else 0,
            )
            self.live_context.current_activity = self._describe_grounding(wt_out)
            self._task_stall = 0
            self._task_review_pending = False
            self.live_context.current_activity = f"开始农活：{self.task.brief()}"
            return "started"
        if str(params.get("capability") or "") == "facility_batch":
            from ..tasks.facility_task import FacilityTask

            self.task = FacilityTask(executor=self.executor, world=self.world, rest=self.rest,
                                     action_key=str(params.get("action") or ""),
                                     progress=self._set_progress)
            self._task_stall = 0
            self._task_review_pending = False
            self.live_context.current_activity = "开始设施交互"
            return "started"
        machine = params.get("machine")
        if isinstance(machine, dict) or machine is True:
            if self.wt is None:
                raise RuntimeError("MachineTask 启动前 WT 未装配")
            try:
                wt_out, _report, _meta = self._ground_step(step)
            except WTError as exc:
                return self._task_rejected(step, f"WT 拒收，无法启动机器任务：{exc}")
            if wt_out.destination_resolution_mode == "escalate_to_main_llm" or wt_out.needs_escalation.get("required"):
                return self._task_rejected(step, f"WT 判定机器任务需升级：{wt_out.arrival_action.escalation_reason}")
            from ..tasks.machine_task import MachineTask

            machine_item = str(params.get("item") or (machine.get("item") if isinstance(machine, dict) else "") or "")
            self.task = MachineTask(executor=self.executor, world=self.world, rest=self.rest,
                                    progress=self._set_progress,
                                    item=machine_item)
            self._task_stall = 0
            self._task_review_pending = False
            self.live_context.current_activity = "开始收机器产物"
            return "started"
        return "skipped"

    def _step_task(self) -> Dict[str, Any]:
        """推进当前长任务并按停滞情况结束。"""
        task = self.task
        if task is None:
            return {"task": "none"}
        try:
            result = task.step()
        except Exception as exc:
            self.last_error = f"任务执行失败：{exc}"
            result = ExecResult(ok=False, mode="task", message=str(exc), needs_escalation=True,
                                escalation_reason=f"任务异常：{exc}")
        self.last_result = result
        try:
            self._after_action_refresh(result)
        except Exception:  # noqa: BLE001 - 刷新失败不能影响任务推进
            pass
        try:
            self._refresh_snapshot(self.rest.state().get("meta") or {})
        except StardewRestError as exc:
            self.last_error = f"任务推进后刷新快照失败：{exc}"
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
                except Exception as exc:
                    self.last_error = f"写入 task_done 记忆失败：{type(exc).__name__}: {exc}"
            return {"task": "done", "brief": brief, "result": result.to_dict()}
        return {"task": "running", "brief": task.brief(), "result": result.to_dict()}

    def _cancel_task(self) -> None:
        """取消当前长任务并通知游戏取消动作。"""
        if self.task is not None:
            self._last_task_brief = {}
            self.task = None
        self._task_review_pending = False
        self._task_stall = 0
        try:
            self.rest.get("/cancel", timeout=3.0)
        except StardewRestError as exc:
            self.last_error = f"取消游戏动作失败：{exc}"

    def _task_brief(self) -> Dict[str, Any]:
        """当前/刚结束的长任务（挖矿/农场）进度，给 LLM 审查用。"""
        task = getattr(self, "task", None)
        if task is not None:
            try:
                return task.brief()
            except Exception:
                return {}
        return dict(getattr(self, "_last_task_brief", {}) or {})

    def _p0_interrupt(self, reason: str) -> None:
        """P0 保命打断：出矿、清队列、进入本地救援态。"""
        task = getattr(self, "task", None)
        if task is not None and callable(getattr(task, "in_mine", None)) and task.in_mine():
            leave_res = task._leave(ExecResult(mode="p0_leave"))
            if not getattr(leave_res, "ok", False):
                self._survival_notice = f"P0 出矿失败：{getattr(leave_res, 'message', '')[:120]}"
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
        except StardewRestError as exc:
            self.last_error = f"P0 打断时 /cancel 失败：{exc}"
        activity = {
            "health_critical": "血量告急，先跑路/补血",
            "energy_depleted": "体力见底，得先休息",
            "past_midnight": "快到晕倒时间，赶紧回家睡觉",
        }.get(reason, reason)
        self.live_context.current_activity = activity
        self.live_context.current_thought = f"P0 打断：{reason}"
        if reason == "health_critical" and getattr(self, "moments", None) is not None:
            self.moments.mark_danger(
                int(self.live_context.health or 1),
                max(1, int(self.live_context.max_health or 1)),
                str(self.live_context.location or ""),
            )
        self._survival_notice = f"{activity}；这是保命打断，不是正常行动。你当时是什么感受、怕不怕，自己写进 notes/日记。"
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
        # 回血后恢复正常活动：白天因 health_critical 触发 P0、吃药/离开矿洞后血量已回到
        # 安全线以上且未到 23:00，就不该再"回家睡觉"白废一天。
        if self._p0_action == "health_critical" \
                and not loc.startswith(("UndergroundMine", "MineShaft")) \
                and health > max_health * float(getattr(self, "p0_health_ratio", 0.5) or 0.5) \
                and clock < 2300:
            self._p0_action = ""
            self._survival_notice = ""
            self.live_context.current_thought = ""
            return {"p0_recovered": "health_critical", "health": health, "clock": clock}
        if loc.startswith(("UndergroundMine", "MineShaft")):
            from ..mine_task import MineTask

            task = MineTask(executor=self.executor, world=self.world, rest=self.rest,
                            target_floor=0, game_hours=0.1, progress=self._set_progress)
            task._leave(res)
            self._refresh_snapshot(meta)
            if not res.ok:
                self.last_error = f"P0 出矿失败：{res.message[:160]}"
            return {"p0": self._p0_action, "action": "leave_mine", "ok": res.ok,
                    "error": "" if res.ok else res.message[:160]}
        food = ""
        for it in (meta.get("inventory") or []):
            try:
                edible = int(it.get("edible") or 0)
            except (TypeError, ValueError) as exc:
                self.last_error = f"背包 edible 字段异常：{exc}"
                edible = 0
            if edible > 0 and int(it.get("count") or 0) > 0:
                food = str(it.get("name") or "")
                break
        eat_ratio = max(0.5, float(getattr(self, "p0_health_ratio", 0.5) or 0.5) + 0.1)
        if health <= max_health * eat_ratio and food:
            try:
                ack = self.rest.command("eat", {"item": food}, timeout=60.0)
            except StardewRestError as exc:
                return {"p0": self._p0_action, "action": "eat", "error": str(exc)}
            if self.memory is not None:
                self.memory.add_event("risk", f"P0 吃 {food} 回血", importance=3,
                                      clock=self.live_context.clock, location=loc)
            self._refresh_snapshot(meta)
            return {"p0": self._p0_action, "action": "eat", "ok": bool(ack.get("ok"))}
        home = self.mp_home()
        if loc != home:
            if self.executor is None:
                return {"p0": self._p0_action, "action": "go_home", "ok": False, "error": "executor 未装配"}
            ok = bool(self.executor._travel(home, res, self._set_progress, exact_map=True))
            self._refresh_snapshot(self.rest.state().get("meta") or {})
            if not ok:
                self.last_error = f"P0 回家失败：{res.message[:160]}"
            return {"p0": self._p0_action, "action": "go_home", "ok": ok,
                    "error": "" if ok else res.message[:160]}
        # 联机时游戏不会因为在等别人就暂停：sleep 要留足「走回小屋 + 等全员上床」的时间
        sleep_args = {"house": home} if self.mp.active else {}
        sleep_timeout = 420.0 if self.mp.active else 300.0
        try:
            ack = self.rest.command("sleep", sleep_args, timeout=sleep_timeout)
        except StardewRestError as exc:
            self.last_error = f"P0 睡觉失败：{exc}"
            return {"p0": self._p0_action, "action": "sleep", "ok": False, "error": str(exc)}
        if not ack.get("ok"):
            self.last_error = f"P0 睡觉未被游戏接受：{str(ack.get('result') or '')[:200]}"
            return {"p0": self._p0_action, "action": "sleep", "ok": False,
                    "error": str(ack.get("result") or "")[:200]}
        self._p0_action = ""
        self._p0_reason = ""
        self._idle_until = time.time() + 30.0
        return {"p0": "sleep", "action": "sleep", "ok": True}