"""StardewAgentController 组合类：tick 主循环 + WT 接地/执行。"""
from __future__ import annotations

import copy
import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple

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
        if isinstance(getattr(self, "_last_ui", None), dict) and self._last_ui:
            self._last_ui["cleared"] = True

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
            self._budget_waiting_bed = False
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

        # 联机白天预算耗尽待睡态：人在屋里轻轮询，不刷日志、不阻塞队友聊天/快回；
        # 一旦有队友上床、队友全下线，或到 22:00（兼容挂机服）就立刻上床睡觉。
        if not self.active_step and not self.macro_queue and getattr(self, "_budget_waiting_bed", False):
            if self._budget_ready_to_sleep(meta):
                self._budget_waiting_bed = False
                self._sleep_on_budget(meta=meta)
                return {"budget_sleep": True}
            return {"budget_waiting_bed": True}

        if not self.active_step and not self.macro_queue:
            if time.time() >= getattr(self, "_idle_until", 0.0):
                self._request_macro_plan()
                if self.macro is not None and str(getattr(self.macro, "mode", "")) == "wait":
                    self._idle_until = time.time() + 60.0
                    return {"wait": True, "backoff_sec": 60}

        if not self.active_step and self.macro_queue:
            self.active_step = self.macro_queue.pop(0)
            self.active_step.status = "active"
            self._current_step_kind = str(getattr(self.active_step.target_hint, "kind", "") or "")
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
        self._current_step_kind = str(getattr(step.target_hint, "kind", "") or "")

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
            try:
                self._after_action_refresh(result)
            except Exception:  # noqa: BLE001 - 破障标脏刷新失败不能打断跨图
                pass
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

    # 会改变地形/作物/放置物的动作：做完要重新拉当前地图，否则 WT 的树/石/箱子候选会一直是旧数据
    _MAP_ACTIONS = frozenset({
        "chop_tree", "mine_rock", "clear_area", "harvest", "harvest_crops", "till_area",
        "plant_seeds", "collect_forage", "use_tool", "water_crops", "place_item",
    })

    def _refresh_current_map(self, map_name: str = "", min_interval: float = 1.0,
                             force: bool = False) -> bool:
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
        if not force:
            dirty = False
            is_dirty = getattr(self.world, "is_dirty", None)
            if callable(is_dirty):
                try:
                    dirty = bool(is_dirty(name))
                except Exception:  # noqa: BLE001
                    dirty = False
            if not dirty:
                synced_at = getattr(self.world, "synced_at", None)
                if callable(synced_at):
                    try:
                        last = float(synced_at(name))
                    except Exception:  # noqa: BLE001
                        last = float(getattr(self, "_map_refresh_ts_by_map", {}).get(name, 0.0) or 0.0)
                else:
                    last = float(getattr(self, "_map_refresh_ts_by_map", {}).get(name, 0.0) or 0.0)
                if now - last < min_interval:
                    return False
        try:
            payload = self.rest.location(name, passability=True)
        except StardewRestError:
            return False
        if not isinstance(payload, dict) or not payload:
            return False
        self._map_refresh_ts = now
        try:
            self._map_refresh_ts_by_map[name] = now
        except Exception:  # noqa: BLE001 - 旧实例没有该字段时退回全局时间戳
            pass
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
            marker = getattr(self.world, "mark_synced", None)
            if callable(marker):
                marker(name)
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
        """地形动作/寻路破障后刷新当前地图；矿洞里 MineTask 自己读实时图，非脏时跳过。"""
        action = str(getattr(result, "action", "") or "")
        loc = str(getattr(result, "final_map", "") or getattr(self.live_context, "location", "") or "")
        dirty = False
        is_dirty = getattr(self.world, "is_dirty", None)
        if callable(is_dirty):
            try:
                dirty = bool(is_dirty(loc))
            except Exception:  # noqa: BLE001
                dirty = False
        if action not in self._MAP_ACTIONS and not dirty:
            return
        if not dirty and MINE_INTERIOR_RE.search(loc):
            return
        msg = str(getattr(result, "message", "") or "") + str(getattr(result, "escalation_reason", "") or "")
        stale_empty = (
            action in ("chop_tree", "mine_rock")
            and ("空地" in msg or "没有可作用" in msg)
        )
        self._refresh_current_map(loc, min_interval=0.5,
                                  force=bool(getattr(result, "ok", False)) or dirty or stale_empty)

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

    def _water_map(self, cur: str) -> str:
        """返回可灌水/钓鱼的真实水边地图；当前图没有水时回退 Farm。

        空串表示世界数据里完全没有水点信息（保持原地图，交给执行器诚实失败）。
        """
        world = self.world
        if world is None:
            return ""
        try:
            spots = dict(getattr(world, "fishing", None) or {})
        except Exception:  # noqa: BLE001 - 世界数据异常按“未知”处理
            return ""
        if not spots:
            return ""
        if cur and spots.get(cur):
            return cur
        if spots.get("Farm"):
            return "Farm"
        for name in ("IslandWest", "Beach", "Forest", "Mountain", "Town", "Woods"):
            if spots.get(name):
                return name
        for name in sorted(spots):
            if spots.get(name):
                return name
        return ""

    def _nearest_resource_tile(self, kind: str, maps: List[str],
                               meta: Optional[Dict[str, Any]] = None) -> Tuple[str, Optional[Tuple[int, int]]]:
        """从真实世界索引里找最近的树/石头格；返回 (map_name, (x, y))。"""
        index = getattr(self.wt, "world_index", None) if self.wt is not None else None
        key = {"tree": "trees", "rock": "rocks"}.get(kind)
        if index is None or not key:
            return "", None
        pos = None
        player = (meta or {}).get("player") or {}
        try:
            pos = (int(player.get("tile_x")), int(player.get("tile_y")))
        except (TypeError, ValueError):
            pos = None
        for name in maps:
            if not name:
                continue
            try:
                tiles = list((index._map_objects(name) or {}).get(key) or [])
            except Exception:  # noqa: BLE001 - 索引缺图/坏数据时继续找下一张
                continue
            if not tiles:
                continue
            if pos is not None:
                tiles.sort(key=lambda t: abs(int(t.get("x") or 0) - pos[0])
                           + abs(int(t.get("y") or 0) - pos[1]))
            tile = tiles[0]
            return name, (int(tile.get("x") or 0), int(tile.get("y") or 0))
        return "", None

    # WT v3.1 的训练正例固定是这 7 件工具 + has_rod=True；新档前期缺鱼竿/剑时，
    # 喂真实工具列表会让 1.7B 模型走“缺工具”伪捷径（摸猫、商店也判升级）。
    _WT_BASELINE_TOOLS = (
        "斧头", "锄头", "喷壶（水 40/40）", "十字镐", "镰刀", "竹鱼竿", "生锈的剑",
    )
    _TOOL_BY_CMD = {
        "chop_tree": "axe",
        "mine_rock": "pickaxe",
        "fish": "fishingrod",
        "refill_can": "wateringcan",
        "water_crops": "wateringcan",
    }
    _CMD_BY_KIND = {
        "tree": "chop_tree",
        "rock": "mine_rock",
        "water_shore": "fish",
        "water_source": "refill_can",
    }
    _CMD_BY_TOOL = {
        "wateringcan": "refill_can",
        "fishingrod": "fish",
        "axe": "chop_tree",
        "pickaxe": "mine_rock",
    }

    @staticmethod
    def _tool_token_from_reason(reason: str) -> str:
        """只解析“缺少……”这一小句里的工具名；不拿整句里的原语名做判断。"""
        m = re.search(r"缺少\s*([^，,。;；\s]{1,16})", reason)
        if not m:
            return ""
        clause = m.group(1)
        if "喷壶" in clause or "水壶" in clause:
            return "wateringcan"
        if "鱼竿" in clause:
            return "fishingrod"
        if "斧" in clause:
            return "axe"
        if "镐" in clause:
            return "pickaxe"
        return ""

    def _meta_has_tool(self, token: str, meta: Optional[Dict[str, Any]]) -> bool:
        """工具是否真在背包：有 meta 就只查这份真实快照，避免额外 REST；无 meta 才问执行器。"""
        if meta:
            player = meta.get("player") or {}
            if token == "fishingrod" and player.get("has_rod"):
                return True
            for it in meta.get("inventory") or []:
                name = str(it.get("name") or "").lower()
                if not name:
                    continue
                if token == "axe" and "斧" in name:
                    return True
                if token == "pickaxe" and "镐" in name:
                    return True
                if token == "fishingrod" and ("鱼竿" in name or "rod" in name):
                    return True
                if token == "wateringcan" and ("喷壶" in name or "水壶" in name):
                    return True
            # meta 里没找到不代表一定没有（可能字段缺失/刚拾取）：继续让执行器按实时快照复核。
        if self.executor is not None:
            try:
                return bool(self.executor._has_tool(token))
            except Exception:  # noqa: BLE001 - 执行器不可用时按没有处理
                return False
        return False

    def _repair_false_tool_escalation(self, wt_out: Any, step: MacroPlanStep,
                                      meta: Optional[Dict[str, Any]] = None) -> None:
        """WT 小模型会误报“背包缺少 X”，但真实背包里有工具。

        正确逻辑不是“从整句里捞原语”，而是：
        1. 只解析“缺少……”这一小句里的工具名（喷壶/鱼竿/斧/镐）；
        2. 工具名给出 WT 想补的工具，步骤 kind 给出这一步真正要做的语义动作；
        3. 两者冲突时以步骤 kind 为准（例如 kind=crop 浇水 + 缺喷壶，即使原因里写了 fish，
           也补喷壶/灌水，不能改成去钓鱼）；
        4. 只有“该动作真正需要的工具”确实在背包里，才修复并清掉假升级。
        """
        if self.executor is None:
            return
        reason = (str((wt_out.needs_escalation or {}).get("reason") or "")
                  + str(wt_out.arrival_action.escalation_reason or ""))
        if "缺少" not in reason:
            return
        kind = str(getattr(getattr(step, "target_hint", None), "kind", "") or "")
        intent = str(getattr(step, "intent_text", "") or "")
        kind_cmd = self._CMD_BY_KIND.get(kind, "")
        if kind == "crop":
            # 浇水/灌水才修工具；收获、播种、翻地不因为 WT 误报缺工具就改成 refill_can。
            if "浇" in intent:
                kind_cmd = "water_crops"
            elif "灌" in intent or "补水" in intent:
                kind_cmd = "refill_can"
            else:
                self._log_runtime("repair_tool", applied=False, step=step.step_id, hint_kind=kind,
                                  reason=reason[:240], why="crop_not_watering")
                return
        tool_token = self._tool_token_from_reason(reason)
        if not tool_token:
            self._log_runtime("repair_tool", applied=False, step=step.step_id, hint_kind=kind,
                              reason=reason[:240], why="no_tool_token")
            return
        tool_cmd = self._CMD_BY_TOOL.get(tool_token, "")
        # kind 是主 LLM 的语义意图；WT 的“缺某工具”只作为触发信号。
        cmd = kind_cmd if (kind_cmd and tool_cmd != kind_cmd) else (tool_cmd or kind_cmd)
        token = self._TOOL_BY_CMD.get(cmd, "")
        if not cmd or not token:
            self._log_runtime("repair_tool", applied=False, step=step.step_id, hint_kind=kind,
                              reason=reason[:240], why="no_primitive")
            return
        if not self._meta_has_tool(token, meta):
            self._log_runtime("repair_tool", applied=False, step=step.step_id, hint_kind=kind,
                              cmd=cmd, tool=token, claimed=tool_token,
                              reason=reason[:240], why="tool_really_missing")
            return
        cur = str(getattr(self.live_context, "location", "") or "")
        tile = wt_out.destination.target_tile
        if cmd in ("chop_tree", "mine_rock"):
            if not tile:
                resource_kind = "tree" if cmd == "chop_tree" else "rock"
                tile_map, tile = self._nearest_resource_tile(resource_kind, [cur, "Farm"], meta)
            else:
                # 人可能在室内，WT 给的树/石坐标属于它自己的目标地图，不能强行写成 cur。
                tile_map = str(wt_out.destination.map_name or cur)
            if not tile or not tile_map:
                self._log_runtime("repair_tool", applied=False, step=step.step_id, hint_kind=kind,
                                  cmd=cmd, reason=reason[:240], why="no_target_tile")
                return
        elif cmd == "water_crops":
            # WaterCrops 是区域原语，Mod 会处理空壶自动灌水；不要让执行器走一个假的静态 tile。
            tile_map = cur if cur in ("Farm", "IslandWest", "Greenhouse") else "Farm"
            tile = None
        else:
            # 客机小屋/农舍/商店室内没有水：禁止执行器在屋里灌水/钓鱼，改去真实水边。
            tile_map = self._water_map(cur) or cur
            if not tile_map:
                return
            if tile_map != cur:
                tile = None
        same_map = bool(tile_map) and tile_map == cur
        if tile_map:
            wt_out.map = tile_map
            wt_out.destination.map_name = tile_map
        wt_out.destination.target_tile = tuple(tile) if tile else None
        wt_out.destination_resolution_mode = ("exact_local_entity" if same_map
                                              else "cross_map_known_entity")
        wt_out.arrival_action.execution_owner = "local_primitive"
        wt_out.arrival_action.primitive_cmd = cmd
        wt_out.arrival_action.primitive_args = dict(wt_out.arrival_action.primitive_args or {})
        # fish / refill_can / water_crops 由执行器找实时钓点、水源或农田，不需要 WT 的静态 tile。
        if cmd in ("fish", "refill_can", "water_crops"):
            wt_out.move_strategy = "move_to_area" if same_map else "cross_map_then_act"
        else:
            wt_out.move_strategy = "move_to_tile" if same_map else "cross_map_then_act"
        wt_out.needs_escalation = {"required": False, "reason": ""}
        wt_out.arrival_action.escalation_reason = ""
        self._log_runtime("repair_tool", applied=True, step=step.step_id, hint_kind=kind, cmd=cmd,
                          tool=token, claimed=tool_token, map=tile_map,
                          tile=list(tile) if tile else None, reason=reason[:240])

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
        # 客机小屋会被喂成 FarmHouse；location_hint 若也写的是真实小屋名，必须同步映射，
        # 否则 WT 输出 FarmHouse 会被校验判成“和 hint 不一致”连续拒收。
        wt_step = step
        if self.mp.active and wt_cur != cur:
            hint = str(getattr(getattr(step, "target_hint", None), "location_hint", "") or "")
            if hint and hint == cur:
                wt_step = copy.deepcopy(step)
                wt_step.target_hint.location_hint = wt_cur
        # 树/石/作物/采集类目标：WT 的候选来自 WorldData；单机没有热同步，
        # 先刷新当前地图，避免拿已经砍掉的树当目标（执行器会对着空地挥斧头）。
        step_kind = str(getattr(getattr(step, "target_hint", None), "kind", "") or "")
        if step_kind in ("tree", "rock", "crop", "forage", "debris") and self.world is not None:
            self._refresh_current_map(cur, min_interval=10.0)
        # WT v3.1 训练正例固定带满 7 件工具 + has_rod=True；新档前期缺鱼竿/剑时，
        # 喂真实工具列表会让 1.7B 模型把摸猫/商店/浇水也判成“缺工具”升级。
        # 所以这里先用真实背包做硬前置检查，通过后再喂训练分布；执行层仍按真实背包再校验。
        required_tool = {
            "tree": "axe",
            "rock": "pickaxe",
            "water_shore": "fishingrod",
            "water_source": "wateringcan",
        }.get(step_kind)
        if required_tool and not self._meta_has_tool(required_tool, meta):
            tool_name = {"axe": "斧头", "pickaxe": "十字镐",
                         "fishingrod": "鱼竿", "wateringcan": "喷壶"}[required_tool]
            raise WTError(f"本地前置检查：背包确实没有{tool_name}，无法执行 {step_kind} 任务；"
                          "请主 LLM 先获取工具或改计划")
        tools = list(self._WT_BASELINE_TOOLS)
        pos = (int(player.get("tile_x") or 0), int(player.get("tile_y") or 0))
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
        no_slot_kinds = ("shipping_bin", "chest", "shop", "pet", "animal", "npc", "tv", "home")
        wt_free = max(1, raw_free) if step_kind in no_slot_kinds else raw_free
        extra = {
            # 训练分布里正例恒为 True；真实缺鱼竿的 water_shore 已在上面本地拦下。
            "has_rod": True,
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
        wt_started = time.time()
        wt_out, report = self.wt.ground_step(
            wt_step, wt_cur, pos,
            "rain" if game.get("raining") else ("snow" if game.get("snowing") else "sun"),
            int(game.get("time") or 600), tools, local_objs, local_ents, extra,
        )
        self.ledger.wt_calls += 1
        wt_reason = str(wt_out.arrival_action.escalation_reason
                        or (wt_out.needs_escalation or {}).get("reason") or "")
        self._log_runtime("wt_call", step=step.step_id, elapsed=round(time.time() - wt_started, 3),
                          valid=bool(report.valid),
                          intent=str(step.intent_text or "")[:40],
                          hint_kind=str(getattr(step.target_hint, "kind", "") or ""),
                          hint=str(getattr(step.target_hint, "location_hint", "") or ""),
                          location=cur,
                          tools=list(tools)[:12],
                          mode=str(wt_out.destination_resolution_mode or ""),
                          destination=str(wt_out.destination.map_name or ""),
                          primitive=str(wt_out.arrival_action.primitive_cmd or ""),
                          reason=wt_reason[:300])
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
        # 联机客机：LLM 说的 FarmHouse 实际是自己小屋；必须按映射后的真实地图比较，
        # 否则已经进小屋后 hint 仍不等于 cur，会每 0.15s 无限 travel_keep 卡死。
        target_map = self.mp.resolve_dest(hint) if (self.mp.active and hint) else hint
        if (hint and hint != "unknown" and target_map and target_map != cur
                and step.goal_type != "capability" and self.world is not None
                and (hint in self.world.known_maps() or target_map in self.world.known_maps())):
            tries = getattr(self, "_travel_tries", None)
            if not isinstance(tries, dict):
                tries = self._travel_tries = {}
            if int(tries.get(step.step_id, 0)) < 1:
                travel = ExecResult(ok=True, mode="travel_keep", message=f"先前往 {target_map}")
                if self.executor._travel(target_map, travel, self._set_progress):
                    tries[step.step_id] = int(tries.get(step.step_id, 0)) + 1
                    return travel
                if not travel.escalation_reason:
                    travel.escalation_reason = f"无法前往 LLM 指定的 {target_map}：{travel.message or '寻路失败'}"
                travel.ok = False
                travel.needs_escalation = True
                return travel
            # 同一步最多预跨图 1 次：走了还没到就交给 WT/升级，绝不原地 0.15s 循环。
        if cap and cap != "facility_batch":
            from ..execution.services import run_service

            cap_params = dict(step.params or {})
            if cap == "mp_say" and not str(cap_params.get("text") or "").strip():
                cap_params["text"] = str(step.intent_text or "嗨").strip()[:120]
            cap_started = time.time()
            try:
                cap_result = run_service(
                    str(cap),
                    cap_params,
                    self.executor,
                    self.rest,
                    self.world,
                    self._set_progress,
                )
            except Exception as exc:  # noqa: BLE001 - 能力实现抛错不能打穿 tick，必须转成升级
                detail = f"{type(exc).__name__}: {exc}"
                self.audit.record("service_error", str(cap), False, [detail], step.step_id)
                self.last_error = f"能力 {cap} 执行异常：{detail}"
                self._log_runtime("exec_result", step=step.step_id, capability=str(cap),
                                  ok=False, mode="service_error", needs_escalation=True,
                                  escalation_reason=f"能力 {cap} 执行异常：{detail}"[:300],
                                  elapsed=round(time.time() - cap_started, 3))
                return ExecResult(ok=False, mode="service_error", needs_escalation=True,
                                  escalation_reason=f"能力 {cap} 执行异常：{detail}")
            self._log_runtime("exec_result", step=step.step_id, capability=str(cap),
                              action=str(cap_result.action or ""), ok=bool(cap_result.ok),
                              mode=str(cap_result.mode or ""),
                              needs_escalation=bool(cap_result.needs_escalation),
                              escalation_reason=str(cap_result.escalation_reason or "")[:300],
                              elapsed=round(time.time() - cap_started, 3),
                              message=str(cap_result.message or "")[:240])
            try:
                self._after_action_refresh(cap_result)
            except Exception:  # noqa: BLE001 - 能力后的破障标脏刷新失败不能打穿 tick
                pass
            return cap_result
        epoch = self.plan_epoch
        try:
            wt_out, report, meta = self._ground_step(step)
        except WTError as exc:
            detail = "；".join(getattr(exc, "errors", [])[:4]) or str(exc)
            self.audit.record("wt_v3_reject", str(exc), False, getattr(exc, "errors", [str(exc)]), step.step_id)
            hint_text = str(getattr(step.target_hint, "location_hint", "") or "")
            loc = str(getattr(self.live_context, "location", "") or "")
            self._log_runtime("wt_reject", source="WTError", step=step.step_id,
                              location=loc, hint=hint_text, errors=str(detail)[:400])
            key = (str(step.intent_text), str(getattr(step.target_hint, "kind", "") or ""), hint_text)
            n = int(getattr(self, "_wt_reject_streak", {}).get(key, 0)) + 1
            self._wt_reject_streak[key] = n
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
            self._log_runtime("wt_reject", source="invalid", step=step.step_id,
                              location=str(getattr(self.live_context, "location", "") or ""),
                              errors=str(detail)[:400])
            return ExecResult(ok=False, mode="wt_invalid", needs_escalation=True,
                              escalation_reason=f"WT 校验失败：{detail}")
        if str(getattr(step.target_hint, "kind", "") or "") == "npc":
            self._ensure_npc_tracking(wt_out, step, meta)
        self._repair_false_tool_escalation(wt_out, step, meta)
        # 出 WT：客机拿到的 “FarmHouse” 必须落回自己的小屋（真正去主机家走 mp_visit_house）。
        if self.mp.active:
            logical = str(wt_out.destination.map_name or "")
            real = self.mp.resolve_dest(logical)
            if real != logical:
                wt_out.destination.map_name = real
                # 小屋和农舍布局不一定完全一致，坐标交给游戏侧重新找
                wt_out.destination.target_tile = None
        self.live_context.current_activity = self._describe_grounding(wt_out)
        started = time.time()
        result = self.executor.execute(wt_out, step, on_progress=self._set_progress)
        self._log_runtime("exec_result", step=step.step_id, action=str(result.action or ""),
                          ok=bool(result.ok), mode=str(result.mode or ""),
                          needs_escalation=bool(result.needs_escalation),
                          escalation_reason=str(result.escalation_reason or "")[:300],
                          elapsed=round(time.time() - started, 3),
                          message=str(result.message or "")[:240])
        try:
            self._after_action_refresh(result)
        except Exception:  # noqa: BLE001 - 刷新失败不能影响动作结果
            pass
        if wt_out.arrival_action.execution_owner == "local_primitive" and result.ok:
            self.ledger.local_primitives += 1
        if result.searched:
            self.ledger.candidate_retries += max(0, len(result.searched) - 1)
        return result