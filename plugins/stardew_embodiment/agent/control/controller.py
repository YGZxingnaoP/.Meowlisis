"""StardewAgentController 组合类：tick 主循环 + WT 接地/执行。"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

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
        save = str(state.get("save") or "")
        if save and self.memory is not None and getattr(self.memory, "save_name", "") != save:
            try:
                self.memory.set_save_scope(save)
                if getattr(self, "moments", None) is not None:
                    self.moments.path = self.memory.root / "moments_state.json"
            except Exception as exc:  # noqa: BLE001 - 切存档失败不能打穿控制循环
                self.last_error = f"切换存档记忆目录失败：{type(exc).__name__}: {exc}"
        self._refresh_snapshot(meta)
        self._mp_tick(meta)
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

        # 过场动画（event_up）但没有菜单：不调主 LLM、不擅自 skip_event，静待动画结束。
        # 节日期间 eventUp 也为真，但那时要能继续 festival greet/start，不能当动画等。
        # 卡住超过 2 分钟才放行，避免 eventUp 残留把控制循环永久挂住。
        is_festival = bool((meta.get("game") or {}).get("festival"))
        if bool(player.get("event_up")) and not is_festival:
            if not self._event_wait_ts:
                self._event_wait_ts = time.time()
            if time.time() - self._event_wait_ts < 120.0:
                self.live_context.current_activity = "正在观看剧情动画，等它播完"
                return {"event_waiting": True}
        else:
            self._event_wait_ts = 0.0

        p0 = None
        if health <= max_health * self._health_ratio(meta):
            p0 = "health_critical"
        elif energy <= self.p0_energy_min:
            p0 = "energy_depleted"
        elif clock >= self._sleep_clock():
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

        # 矿洞里身边有怪、又没在跑 MineTask：先短时自卫（规划/切界面期间不能原地挨打）
        defense = self._auto_defense(meta)
        if defense is not None:
            return defense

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
            status = self._start_task(self.active_step)
            if status == "started":
                return self._step_task()
            if status == "escalated":
                return {"escalated": "task_rejected"}

        step = self.active_step
        if not step:
            return {"idle": True}
        self._current_step_intent = step.intent_text

        result = self._ground_and_execute(step)
        self.last_result = result
        if result.final_map:
            self.live_context.location = str(result.final_map)
        if not self.playing:
            self.active_step = None
            return {"stopped": True, "step": step.step_id, "result": result.to_dict()}
        did_action = bool(result.ok and result.action not in ("", "none"))

        # 显式 location_hint 还没到：先按 LLM 指定地图走过去，下一 tick 再在同一张图接地。
        # 否则 WT 会跨图乱选（日志里 Town 的 npc/shop 被选成 Farm），被校验反复拒收。
        if str(getattr(result, "mode", "")) == "travel_keep":
            step.status = "active"
            self.active_step = step
            hint = str(getattr(step.target_hint, "location_hint", "") or "")
            self.live_context.current_activity = f"先前往 {hint}，到达后继续：{step.intent_text}"
            return {"step": step.step_id, "result": result.to_dict(), "travel_keep": True}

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
            self._fail_streaks = {}
            self._loop_guard_notice = ""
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

    # ───────────────────────── 战斗自卫 / 矿洞红线 ─────────────────────────

    # 会改变地形/作物的动作：做完要重新拉当前地图，否则 WT 的树木/石块候选会一直是旧数据
    _MAP_ACTIONS = frozenset({
        "chop_tree", "mine_rock", "clear_area", "harvest", "till_area",
        "plant_seeds", "collect_forage", "use_tool", "water_crops",
    })

    def _refresh_current_map(self, map_name: str = "", min_interval: float = 1.0) -> bool:
        """把当前地图的实时网格写回 WorldData，并清空 WT/作物缓存。

        单机没有联机热同步，砍掉的树仍留在 datasets 的静态树木表里；不刷新的话 WT 会
        反复把同一棵已经不存在的树当成目标，执行器只能对空地挥斧头。
        """
        if self.world is None:
            return False
        name = str(map_name or self.live_context.location or "")
        if not name:
            return False
        now = time.time()
        if now - float(getattr(self, "_map_refresh_ts", 0.0) or 0.0) < min_interval:
            return False
        try:
            payload = self.rest.location(name, passability=True)
        except StardewRestError:
            return False
        if not isinstance(payload, dict) or not payload:
            return False
        self._map_refresh_ts = now
        try:
            from ..perception.world_index import MapInfo

            self.world._maps[name] = payload
            self.world.locations[name] = MapInfo(
                name=name,
                display=str(payload.get("display") or ""),
                type=str(payload.get("type") or ""),
                outdoors=bool(payload.get("outdoors")),
                width=int(payload.get("width") or 0),
                height=int(payload.get("height") or 0),
            )
            self.world._crop_index = None
            self.world._forage_index = None
            self.world._farm_plots_cache.clear()
        except Exception:  # noqa: BLE001 - 刷新失败不能打穿控制循环
            pass
        index = getattr(self.wt, "world_index", None) if self.wt is not None else None
        if index is not None:
            try:
                index.invalidate()
            except Exception:  # noqa: BLE001
                pass
        try:
            self.rest.clear_location_cache()
        except Exception:  # noqa: BLE001
            pass
        return True

    def _after_action_refresh(self, result: Any) -> None:
        """地形动作完成后刷新当前地图；矿洞里 MineTask 自己每次读实时图，跳过。"""
        action = str(getattr(result, "action", "") or "")
        if action not in self._MAP_ACTIONS:
            return
        loc = str(getattr(self.live_context, "location", "") or "")
        if MINE_INTERIOR_RE.search(loc):
            return
        self._refresh_current_map(min_interval=0.5)

    def _has_healing_food(self, meta: Dict[str, Any]) -> bool:
        for it in (meta.get("inventory") or []):
            try:
                if int(it.get("edible") or 0) > 0 and int(it.get("count") or 0) > 0:
                    return True
            except (TypeError, ValueError):
                continue
        return False

    def _health_ratio(self, meta: Dict[str, Any]) -> float:
        """矿洞里没有回血食物时，把撤退线从 25% 提前到 35%，给跑到出口留时间。"""
        base = float(self.p0_health_ratio)
        loc = str(((meta.get("player") or {}).get("location")) or "")
        if MINE_INTERIOR_RE.search(loc) and not self._has_healing_food(meta):
            base = max(base, 0.35)
        return base

    @staticmethod
    def _nearby_threats(meta: Dict[str, Any], radius: int) -> List[Dict[str, Any]]:
        player = meta.get("player") or {}
        try:
            me = (int(player.get("tile_x") or 0), int(player.get("tile_y") or 0))
        except (TypeError, ValueError):
            return []
        out: List[Dict[str, Any]] = []
        for n in (meta.get("npcs") or []):
            if not n.get("monster") or n.get("threat") is False or n.get("shell_closed"):
                continue
            try:
                mx, my = int(n.get("x")), int(n.get("y"))
            except (TypeError, ValueError):
                continue
            if abs(mx - me[0]) + abs(my - me[1]) <= radius:
                out.append(n)
        return out

    def _auto_defense(self, meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """矿洞里身边有怪、又没有 MineTask 在跑：先短时自卫。"""
        if self.task is not None:
            return None
        loc = str(((meta.get("player") or {}).get("location")) or "")
        if not MINE_INTERIOR_RE.search(loc):
            return None
        threats = self._nearby_threats(meta, 3)
        if not threats:
            return None
        now = time.time()
        fails = int(self._defense_fail or 0)
        # 打不到就逐步退避，别把控制循环全耗在够不着的怪上
        gap = 3.0 if fails <= 0 else min(20.0, 5.0 * fails)
        if now - float(self._defense_ts or 0.0) < gap:
            return None
        self._defense_ts = now
        player = meta.get("player") or {}
        try:
            health = int(player.get("health") or 0)
            max_health = max(1, int(player.get("max_health") or 1))
        except (TypeError, ValueError):
            health, max_health = 0, 1
        if health <= max_health * self._health_ratio(meta) and not self._has_healing_food(meta):
            self._p0_interrupt("health_critical")
            return {"auto_defense": "retreat", "reason": "矿洞内没回血食物且血量过低"}
        self.live_context.current_activity = f"矿洞里被 {len(threats)} 只怪贴近，先自卫"
        try:
            ack = self.rest.command("fight", {"radius": 5, "min_health_percent": 40, "max_seconds": 10},
                                    timeout=30.0)
        except StardewRestError as exc:
            self.last_error = f"矿洞自卫失败：{exc}"
            return {"auto_defense": "error", "error": str(exc)}
        text = str(ack.get("result") or "")
        if ack.get("ok"):
            self._defense_fail = 0
        else:
            self._defense_fail = fails + 1
        if not ack.get("ok") and ("没有武器" in text or "没有能回血的食物" in text or "赶紧撤退" in text):
            # 打不了又跑不掉：直接进 P0 撤退，别站在怪旁边等死
            self._p0_interrupt("health_critical")
            return {"auto_defense": "retreat", "reason": text[:160]}
        return {"auto_defense": bool(ack.get("ok")), "n": len(threats),
                "result": text[:220]}

    def _ensure_npc_tracking(self, wt_out: Any, step: MacroPlanStep, meta: Dict[str, Any]) -> None:
        """NPC 是会走动的：把名字解析成 npc:<name>，强制 track_entity / cross_map_then_track。

        WT 有时只给静态 target_tile；那样执行器走到原地人已经走了，永远交互不到。
        有名字就用名字追；名字为空（“去镇上找个人聊聊”）就用当前地图最近的 NPC。
        """
        name = str(getattr(getattr(step, "target_hint", None), "name", "") or "").strip()
        entity = str(getattr(wt_out.destination, "target_entity_id", "") or "")
        if not name and entity.startswith("npc:"):
            name = entity.split(":", 1)[1].strip()
        cur = str(getattr(self.live_context, "location", "") or "")
        if not name:
            player = meta.get("player") or {}
            pos = (int(player.get("tile_x") or 0), int(player.get("tile_y") or 0))
            npcs = [n for n in (meta.get("npcs") or [])
                    if str(n.get("location") or "") == cur and n.get("x") is not None]
            npcs.sort(key=lambda n: abs(int(n["x"]) - pos[0]) + abs(int(n["y"]) - pos[1]))
            if not npcs:
                return
            name = str(npcs[0].get("name") or "").strip()
            if not name:
                return
            wt_out.destination.map_name = cur
            wt_out.destination.target_tile = None
            wt_out.move_strategy = "track_entity"
        if not name:
            return
        wt_out.destination.target_entity_id = f"npc:{name}"
        wt_out.arrival_action.execution_owner = "local_primitive"
        wt_out.arrival_action.primitive_cmd = "interact"
        wt_out.arrival_action.primitive_args = dict(wt_out.arrival_action.primitive_args or {}, npc=name)
        dest_map = str(wt_out.destination.map_name or "")
        wt_out.move_strategy = ("track_entity" if not dest_map or dest_map == cur
                                else "cross_map_then_track")

    def _ground_step(self, step: MacroPlanStep):
        """真正调用 WT（模型或确定性），返回 (wt_out, report, meta)。"""
        if self.wt is None or self.world is None:
            raise RuntimeError("WT/world 未装配")
        meta = (self.rest.state().get("meta") or {})
        player = meta.get("player") or {}
        game = meta.get("game") or {}
        cur = str(player.get("location") or "")
        # 联机透明边界：客机在自己小屋时喂给 WT 的当前地图临时当作 FarmHouse；
        # 在别人屋里没有单机语义，直接拒绝走 WT（由主 LLM 用 mp_* 处理）。
        wt_cur = cur
        if self.mp.active:
            mapped, boundary = self.mp.wt_map(cur)
            if not mapped:
                raise WTError(boundary)
            wt_cur = mapped
        # 树/石/作物/采集类目标：WT 的候选来自 WorldData；单机没有热同步，
        # 先刷新当前地图，避免拿已经砍掉的树当目标（执行器会对着空地挥斧头）。
        step_kind = str(getattr(getattr(step, "target_hint", None), "kind", "") or "")
        if step_kind in ("tree", "rock", "crop", "forage", "debris") and self.world is not None:
            self._refresh_current_map(cur, min_interval=2.0)
        pos = (int(player.get("tile_x") or 0), int(player.get("tile_y") or 0))
        inv = [i for i in (meta.get("inventory") or []) if i.get("name")]
        tools = [str(i.get("name") or "") for i in inv if i.get("is_tool")]
        if not tools:
            tool_kw = ("斧", "镐", "锄", "喷壶", "水壶", "镰", "鱼竿", "剑", "axe", "pickaxe", "hoe", "can", "scythe", "rod", "sword")
            tools = [str(i.get("name") or "") for i in inv if any(k in str(i.get("name") or "").lower() for k in tool_kw)]
        local_objs: List[Dict[str, Any]] = []
        if self.world is not None:
            # 本地物体必须用真实所在地图（客机在自己的小屋里就是小屋），
            # 不能用喂给 WT 的 FarmHouse 镜像，否则拿到的会是主机农舍的箱子/电视。
            grid_payload = self.world.map_payload(cur) or {}
            scored_objs = []
            for o in (grid_payload.get("objects") or []):
                ox, oy = int(o.get("x") or 0), int(o.get("y") or 0)
                scored_objs.append((abs(ox - pos[0]) + abs(oy - pos[1]), ox, oy, o))
            scored_objs.sort(key=lambda item: item[0])
            for _, ox, oy, o in scored_objs[:16]:
                local_objs.append({
                    "id": f"{str(o.get('name'))}:{ox}:{oy}",
                    "type": str(o.get("type") or "object"),
                    "name": str(o.get("name") or ""),
                    "position": [ox, oy],
                })
        local_ents: List[Dict[str, Any]] = []
        for e in (meta.get("pets") or []):
            local_ents.append({"id": f"pet:{e.get('name')}", "kind": "pet", "name": e.get("name"),
                               "position": [e.get("x"), e.get("y")], "map": e.get("location")})
        for e in (meta.get("npcs") or []):
            local_ents.append({"id": f"npc:{e.get('name')}", "kind": "npc", "name": e.get("name"),
                               "position": [e.get("x"), e.get("y")], "map": e.get("location")})
        local_ents = [e for e in local_ents if str(e.get("map") or "") == cur]
        raw_free = max(0, int(player.get("inventory_slots") or 12) - int(player.get("used_slots") or 0))
        step_kind = str(getattr(getattr(step, "target_hint", None), "kind", "") or "")
        wt_free = max(1, raw_free) if step_kind in ("shipping_bin", "chest", "shop") else raw_free
        extra = {
            "has_rod": player.get("has_rod"),
            "money": player.get("money"),
            "energy": player.get("energy"),
            "max_energy": player.get("max_energy"),
            "health": player.get("health"),
            "max_health": player.get("max_health"),
            "free_slots": wt_free,
            "is_festival": game.get("festival"),
            "menu": (meta.get("menu") or {}).get("type") or "",
        }
        mine_match = MINE_INTERIOR_RE.search(cur)
        extra["in_mine"] = bool(mine_match)
        extra["mine_level"] = int(mine_match.group(1)) if mine_match else 0
        wt_out, report = self.wt.ground_step(
            step, wt_cur, pos,
            "rain" if game.get("raining") else ("snow" if game.get("snowing") else "sun"),
            int(game.get("time") or 600), tools, local_objs, local_ents, extra,
        )
        self.ledger.wt_calls += 1
        self._last_wt = wt_out.to_dict()
        if report.valid:
            try:
                self._wt_reject_streak.pop(
                    (str(step.intent_text), str(getattr(step.target_hint, "kind", "") or ""),
                     str(getattr(step.target_hint, "location_hint", "") or "")), None)
            except Exception:  # noqa: BLE001
                pass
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
        # 跨图目标：LLM 明确给了 location_hint 时先走到那张图，避免 WT 在错误地图上
        # 选到 Farm 之类的候选，然后被 location_hint 校验拒收。
        hint = str(getattr(step.target_hint, "location_hint", "") or "")
        cur = str(getattr(self.live_context, "location", "") or "")
        if (hint and hint != "unknown" and hint != cur and step.goal_type != "capability"
                and self.world is not None and hint in self.world.known_maps()):
            travel = ExecResult(ok=True, mode="travel_keep", message=f"先前往 {hint}")
            if self.executor._travel(hint, travel, self._set_progress):
                return travel
            if not travel.escalation_reason:
                travel.escalation_reason = f"无法前往 LLM 指定的 {hint}：{travel.message or '寻路失败'}"
            travel.ok = False
            travel.needs_escalation = True
            return travel
        if cap and cap != "facility_batch":
            from ..execution.services import run_service

            try:
                return run_service(
                    str(cap),
                    dict(step.params or {}),
                    self.executor,
                    self.rest,
                    self.world,
                    self._set_progress,
                )
            except Exception as exc:  # noqa: BLE001 - 能力实现抛错不能打穿 tick，必须转成升级
                detail = f"{type(exc).__name__}: {exc}"
                self.audit.record("service_error", str(cap), False, [detail], step.step_id)
                self.last_error = f"能力 {cap} 执行异常：{detail}"
                return ExecResult(ok=False, mode="service_error", needs_escalation=True,
                                  escalation_reason=f"能力 {cap} 执行异常：{detail}")
        epoch = self.plan_epoch
        try:
            wt_out, report, meta = self._ground_step(step)
        except WTError as exc:
            detail = "；".join(getattr(exc, "errors", [])[:4]) or str(exc)
            self.audit.record("wt_v3_reject", str(exc), False, getattr(exc, "errors", [str(exc)]), step.step_id)
            hint_text = str(getattr(step.target_hint, "location_hint", "") or "")
            key = (str(step.intent_text), str(getattr(step.target_hint, "kind", "") or ""), hint_text)
            n = int(getattr(self, "_wt_reject_streak", {}).get(key, 0)) + 1
            self._wt_reject_streak[key] = n
            loc = str(getattr(self.live_context, "location", "") or "")
            hint = ""
            if loc:
                hint = (f"（当前在 {loc}；这里可能没有这个目标/商店。不要重复同一目标："
                        "可以 go_map 离开、用 area_exploration 逛，或换一个目标）")
            if n >= 2:
                hint += (f"；同一目标已经连续被 WT 拒收 {n} 次，禁止再发相同的 target_hint，"
                         "请改用 go_map 先去目标地图，或改成 area_exploration/别的目标")
            return ExecResult(ok=False, mode="wt_reject", needs_escalation=True,
                              escalation_reason=f"WT 拒收：{detail}{hint}")
        if epoch != self.plan_epoch:
            return ExecResult(ok=False, mode="stale", message="计划已被更高优先级打断，丢弃旧决策")
        if not report.valid:
            detail = "；".join(str(e) for e in report.errors[:4])
            return ExecResult(ok=False, mode="wt_invalid", needs_escalation=True,
                              escalation_reason=f"WT 校验失败：{detail}")
        if str(getattr(step.target_hint, "kind", "") or "") == "npc":
            self._ensure_npc_tracking(wt_out, step, meta)
        # 出 WT：客机拿到的 “FarmHouse” 必须落回自己的小屋（真正去主机家走 mp_visit_house）。
        if self.mp.active:
            logical = str(wt_out.destination.map_name or "")
            real = self.mp.resolve_dest(logical)
            if real != logical:
                wt_out.destination.map_name = real
                # 小屋和农舍布局不一定完全一致，坐标交给游戏侧重新找
                wt_out.destination.target_tile = None
        self.live_context.current_activity = self._describe_grounding(wt_out)
        result = self.executor.execute(wt_out, step, on_progress=self._set_progress)
        try:
            self._after_action_refresh(result)
        except Exception:  # noqa: BLE001 - 刷新失败不能影响动作结果
            pass
        if wt_out.arrival_action.execution_owner == "local_primitive" and result.ok:
            self.ledger.local_primitives += 1
        if result.searched:
            self.ledger.candidate_retries += max(0, len(result.searched) - 1)
        return result