"""执行器 base mixin：初始化、REST/meta/command、跨图/移动、实体追踪。"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from ..rest_client import StardewRestClient, StardewRestError
from ..schemas_v2 import WTOutputV2
from ..world_data import WorldData
from .exec_types import BUSY_HINTS, COMPLEX_MENU_HINTS, ExecResult, ProgressFn

class ExecutorBaseMixin:
    def __init__(self, rest: StardewRestClient, world: WorldData, max_seconds: float = 300.0,
                 idle_poll: float = 0.25) -> None:
        self.rest = rest
        self.world = world
        self.max_seconds = max_seconds
        self.idle_poll = idle_poll
        self.move_v3 = None
        self.travel_md = None

    def bind_move(self, runner: Any) -> None:
        """插件/测试统一入口：接入 MD 移动与跨图（模组内部寻路已禁用，必须有它）。"""
        self.move_v3 = runner
        from ..travel_md import TravelMD

        self.travel_md = TravelMD(self.rest, self.world, runner.service, runner)

    def _meta(self) -> Dict[str, Any]:
        """读取游戏 meta 快照。"""
        return dict((self.rest.state().get("meta") or {}))

    def _player(self, meta: Dict[str, Any]) -> Dict[str, Any]:
        """取玩家字段。"""
        return dict(meta.get("player") or {})

    def _pos(self, meta: Dict[str, Any]) -> Tuple[int, int]:
        """取玩家当前格子坐标。"""
        p = self._player(meta)
        return int(p.get("tile_x") or 0), int(p.get("tile_y") or 0)

    def _map(self, meta: Dict[str, Any]) -> str:
        """取玩家当前地图名。"""
        return str(self._player(meta).get("location") or "")

    def _menu(self, meta: Dict[str, Any]) -> Dict[str, Any]:
        """取当前菜单。"""
        return dict(meta.get("menu") or {})

    def _complex_menu(self, meta: Dict[str, Any]) -> Optional[str]:
        """判断当前复杂界面类型。"""
        menu = self._menu(meta)
        if not menu or not menu.get("type"):
            return None
        name = str(menu.get("type") or "")
        if any(h.lower() in name.lower() for h in COMPLEX_MENU_HINTS):
            return name
        return None

    def _wait_idle(self, timeout: float = 20.0) -> bool:
        """等待游戏动作空闲。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                meta = self._meta()
            except StardewRestError:
                time.sleep(self.idle_poll)
                continue
            p = self._player(meta)
            if p.get("can_move") and not p.get("using_tool") and not p.get("eating"):
                return True
            time.sleep(self.idle_poll)
        return False

    def _command(self, tool: str, args: Dict[str, Any], timeout: float = 180.0,
                 retries: int = 4) -> Dict[str, Any]:
        """发动作前等空闲；动作被"上一个还在执行"拒绝时退避重试。"""
        last: Dict[str, Any] = {}
        for attempt in range(retries + 1):
            idle = self._wait_idle(10.0)
            if not idle:
                last = {"ok": False, "result": "等待游戏空闲超时（可能卡在界面/长动作），已放弃本次动作"}
                break
            try:
                resp = self.rest.command(tool, args, timeout=timeout, raise_on_error=False)
            except StardewRestError as exc:
                last = {"ok": False, "result": str(exc)}
                time.sleep(0.5 * (attempt + 1))
                continue
            result = str(resp.get("result") or "")
            if not resp.get("ok") and "有界面打开了" in result and attempt == 0:
                last = resp
                time.sleep(0.6)
                continue
            if not resp.get("ok") and any(h in result for h in BUSY_HINTS) and attempt < retries:
                last = resp
                time.sleep(1.0 + attempt)
                continue
            return resp
        return last or {"ok": False, "result": "动作重试耗尽"}

    def _shop_closed_reason(self, map_name: str) -> str:
        """商店/服务地图当前不在营业时间时返回原因（空串表示可以去）。"""
        if not map_name or self.world is None:
            return ""
        try:
            hours = self.world.shop_hours(map_name)
        except Exception:  # noqa: BLE001 - 没有营业信息就当全天可去
            return ""
        if not hours:
            return ""
        try:
            now = int((self._meta().get("game") or {}).get("time") or 0)
        except (TypeError, ValueError, StardewRestError):
            return ""
        open_t, close_t = int(hours[0]), int(hours[1])
        if now < open_t or now >= close_t:
            return (f"{map_name} 现在不营业（营业时间 {open_t // 100:02d}:{open_t % 100:02d}-"
                    f"{close_t // 100:02d}:{close_t % 100:02d}），先去做别的或等到开门")
        return ""

    def _travel(self, dest_map: str, result: ExecResult, progress: Optional[ProgressFn],
                exact_map: bool = False) -> bool:
        """跨图前先出矿再交给 TravelMD。

        exact_map=False 时，联机客机把 WT 的 "FarmHouse" 语义目的地路由回自己的小屋；
        mp_visit_house 这类明确要去主机家的调用传 exact_map=True。
        """
        if not dest_map:
            return False
        if not exact_map:
            try:
                from ..social.mp_sync import get_mp_sync

                dest_map = get_mp_sync().resolve_dest(dest_map)
            except Exception:  # noqa: BLE001 - 联机层不可用时保持原样
                pass
        if self._map(self._meta()) == dest_map:
            result.travel_legs.append(dest_map)
            return True
        if progress:
            progress(f"正前往 {dest_map}")
        cur_now = self._map(self._meta())
        if cur_now.startswith(("UndergroundMine", "MineShaft")) and not dest_map.startswith(("UndergroundMine", "MineShaft")):
            from ..mine_task import MineTask

            leave_res = ExecResult(mode="travel_leave")
            left = MineTask(executor=self, world=self.world, rest=self.rest,
                            target_floor=0, game_hours=0.1)._leave(leave_res)
            if not left:
                result.needs_escalation = True
                result.escalation_reason = f"在矿洞内无法离开，取消跨图：{leave_res.message[:160]}"
                return False
        nav = getattr(self, "travel_md", None)
        if nav is None:
            result.message = "跨图需要 MoveDecision（executor.move_v3 未接入），已拒绝走模组内部寻路"
            return False
        self._wait_idle(30.0)
        res = nav.travel(dest_map, exact=exact_map)
        result.steps += 1
        result.travel_legs.extend(list(res.get("legs") or [dest_map]))
        if res.get("ok") and self._map(self._meta()) == dest_map:
            return True
        result.message = f"MD 跨图 {dest_map} 未到达（当前 {self._map(self._meta())}）：{str(res.get('reason'))[:160]}"
        return False

    def _walk_to(self, tile: Tuple[int, int], result: ExecResult, progress: Optional[ProgressFn]) -> bool:
        """用 MoveDecision v3 走到指定格子，失败即升级。"""
        x, y = int(tile[0]), int(tile[1])

        deadline = time.time() + 3.0
        while True:
            meta = self._meta()
            cur_map = self._map(meta)
            pos = self._pos(meta)
            try:
                payload = self.rest.location_cached(cur_map, 3.0)
                width = int(payload.get("width") or 0)
                height = int(payload.get("height") or 0)
            except (StardewRestError, TypeError, ValueError):
                width = height = 0
            inside = (0 <= pos[0] < width and 0 <= pos[1] < height) if width and height else True
            if inside:
                break
            if time.time() >= deadline:
                result.message = (f"玩家坐标 {(pos[0], pos[1])} 不在 {cur_map} "
                                  f"({width}x{height}) 范围内，拒绝按错误起点寻路")
                if progress:
                    progress(result.message)
                return False
            time.sleep(0.2)

        if progress:
            progress(f"走向 ({x},{y})")
        if not self._wait_idle(5.0):
            p_now = self._player(self._meta())
            if p_now.get("using_tool") or not p_now.get("can_move"):
                result.needs_escalation = True
                result.escalation_reason = "角色仍在工具/钓鱼锁定状态，拒绝带态移动"
                result.message = "等待角色空闲超时（using_tool/不可移动），已中止走路"
                return False
        if self.move_v3 is None or self.world is None:
            result.needs_escalation = True
            result.escalation_reason = "MoveDecision v3 未装配，拒绝使用 Mod 内部寻路"
            return False
        cur_map = self._map(self._meta())
        payload = self.rest.location_cached(cur_map, 3.0)
        map_obj = self.move_v3.service.load_map(payload or self.world.map_payload(cur_map), cur_map)
        if map_obj is None:
            result.needs_escalation = True
            result.escalation_reason = f"读不到 {cur_map} 的真实地图，无法规划走路"
            return False
        walk = self.move_v3.walk(
            map_obj, (x, y), goal=(x, y),
            allow_destroy=True, max_break_cost=5,
            on_progress=progress,
        )
        result.steps += int(walk.get("steps") or 0)
        if walk.get("ok"):
            return True
        result.needs_escalation = True
        result.escalation_reason = f"MoveDecision v3 走到 ({x},{y}) 失败：{walk.get('reason')}"
        result.message = f"walk ({x},{y}) 失败：{walk.get('reason')}"
        return False

    def _find_entity(self, meta: Dict[str, Any], kind: str, name: str) -> Optional[Dict[str, Any]]:
        """在实时实体里按名字查找目标。"""
        key = (name or "").strip().lower()
        if not key:
            return None
        pools: List[Dict[str, Any]] = []
        if kind in ("pet", "animal"):
            pools += list(meta.get("pets") or [])
        pools += list(meta.get("npcs") or [])
        for ent in pools:
            nm = str(ent.get("name") or ent.get("display") or "").strip().lower()
            if key in nm or nm in key:
                return ent
        try:
            live = self.rest.npcs_and_pets()
        except StardewRestError:
            return None
        for ent in list(live.get("npcs") or []) + list(live.get("pets") or []):
            nm = str(ent.get("name") or ent.get("display") or "").strip().lower()
            if key in nm or nm in key:
                return {"name": ent.get("name"), "map": ent.get("map"),
                        "position": list(ent.get("position") or [])}
        return None

    def _track(self, kind: str, name: str, result: ExecResult, progress: Optional[ProgressFn],
               max_rounds: int = 10) -> bool:
        """追踪动态实体：每轮重读实时坐标 → MD 走过去 → 再重读，贴近到 1 格才算追到。"""
        if not name:
            return False
        if progress:
            progress(f"追上 {name}（每轮重读实时坐标）")
        tried_stands: set = set()
        for round_i in range(max_rounds):
            meta = self._meta()
            ent = self._find_entity(meta, kind, name)
            if not ent:
                # meta.npcs 只包含当前地图；跨图追人必须查一次全局 NPC 表
                ent = self._live_entity(name)
            if not ent and kind in ("pet", "animal"):
                pet = self._live_pet(name)
                ent = {"map": pet["map"], "position": list(pet["tile"])} if pet else None
            if not ent:
                return False
            emap = str(ent.get("map") or ent.get("location") or self._map(meta))
            pos = ent.get("position") or (ent.get("x"), ent.get("y"))
            if not isinstance(pos, (list, tuple)) or len(pos) < 2:
                return False
            if emap and emap != self._map(meta):
                if progress:
                    progress(f"{name} 在 {emap}，跨图（第 {round_i + 1} 轮）")
                if not self._travel(emap, result, progress):
                    return False
                meta = self._meta()
            tile = (int(pos[0]), int(pos[1]))
            px, py = self._pos(meta)
            if abs(px - tile[0]) + abs(py - tile[1]) <= 1:
                return True
            stands_fn = getattr(self, "_adjacent_stands", None)
            if callable(stands_fn):
                stands = (stands_fn(emap, tile, exclude=tried_stands)
                          if emap == self._map(meta) else [])
            else:
                one = self._adjacent_stand(emap, tile) if emap == self._map(meta) else None
                stands = [one] if one else []
            if not stands:
                if progress:
                    progress(f"{name} 在 {emap}{tile}，周围没有可站格，直接尝试交互")
                break
            moved = False
            for stand in stands[:4]:
                tried_stands.add(stand)
                if progress:
                    progress(f"{name} 在 {emap}{tile}（第 {round_i + 1} 轮），走到旁边 {stand}")
                if self._walk_to(stand, result, progress):
                    moved = True
                    break
            if not moved:
                if progress:
                    progress(f"{name} 周围可站格都走不到，提前放弃，避免 27s 空撞")
                return False
            meta = self._meta()
            ent = self._find_entity(meta, kind, name)
            pos = (ent or {}).get("position") if ent else None
            if isinstance(pos, (list, tuple)) and len(pos) >= 2:
                px, py = self._pos(meta)
                if abs(px - int(pos[0])) + abs(py - int(pos[1])) <= 1:
                    return True
        return False

    def _live_entity(self, name: str) -> Optional[Dict[str, Any]]:
        try:
            payload = self.rest.npcs_and_pets()
        except StardewRestError:
            return None
        key = (name or "").strip().lower()
        for ent in list(payload.get("pets") or []) + list(payload.get("npcs") or []):
            nm = str(ent.get("name") or ent.get("display") or "").strip().lower()
            if key and (key in nm or nm in key):
                out = dict(ent)
                if not out.get("map"):
                    out["map"] = out.get("location") or out.get("map_name") or ""
                if not out.get("position") and out.get("x") is not None:
                    out["position"] = [out.get("x"), out.get("y")]
                if not out.get("position") and isinstance(out.get("tile"), (list, tuple)):
                    out["position"] = list(out["tile"])
                return out
        return None

    def _apply_owner(self, wt: WTOutputV2, result: ExecResult) -> ExecResult:
        """到达后归主 LLM 管的步骤（对话/商店/节日…）必须挂起：只置升级标记，绝不改 ok。"""
        if wt.arrival_action.execution_owner == "escalate_main_llm":
            result.needs_escalation = True
            result.escalation_reason = (
                wt.arrival_action.escalation_reason
                or (wt.needs_escalation or {}).get("reason")
                or "已到达，接下来需要主 LLM 决策"
            )
        return result

    def _adjacent_stands(self, map_name: str, tile: Tuple[int, int],
                         exclude: Optional[set] = None) -> List[Tuple[int, int]]:
        """返回目标格附近「真实可站」的格子，按离玩家距离排序。

        过滤 passability、objects 和 terrain_features 里的树/灌木/围栏等阻挡物；
        接入 MoveDecision 时优先返回 A* 可达的站格，避免 _track 死撞同一个不可达点。
        """
        try:
            payload = self.rest.location_cached(map_name, 3.0)
        except StardewRestError:
            return []
        if not payload:
            return []
        width = int(payload.get("width") or 0)
        height = int(payload.get("height") or 0)
        if not (width and height):
            return []
        grid = payload.get("passability")
        blocked = set()
        for obj in payload.get("objects") or []:
            try:
                blocked.add((int(obj.get("x")), int(obj.get("y"))))
            except (TypeError, ValueError):
                continue
        for tf in payload.get("terrain_features") or []:
            typ = str(tf.get("type") or "").lower()
            if any(k in typ for k in ("tree", "bush", "fence", "log", "stump", "boulder")):
                try:
                    blocked.add((int(tf.get("x")), int(tf.get("y"))))
                except (TypeError, ValueError):
                    continue
        excludes = set(exclude or ())

        def standable(x: int, y: int) -> bool:
            if not (0 <= x < width and 0 <= y < height):
                return False
            if (x, y) in excludes:
                return False
            if grid is not None:
                try:
                    cell = grid[y][x]
                    ok = bool(cell.get("passable")) if isinstance(cell, dict) else bool(cell)
                    if not ok:
                        return False
                except (IndexError, TypeError):
                    pass
            return (x, y) not in blocked

        pl = (self._meta().get("player") or {})
        me = (int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0))
        cands: List[Tuple[int, int]] = []
        for dx, dy in ((0, 1), (-1, 0), (1, 0), (0, -1)):
            cand = (tile[0] + dx, tile[1] + dy)
            if standable(*cand):
                cands.append(cand)
        cands.sort(key=lambda c: (abs(c[0] - tile[0]) + abs(c[1] - tile[1]),
                                  abs(c[0] - me[0]) + abs(c[1] - me[1])))
        if self.move_v3 is not None and self.world is not None:
            try:
                service = self.move_v3.service
                map_obj = service.load_map(payload or self.world.map_payload(map_name), map_name)
                if map_obj is not None:
                    # A* 已成功加载地图：只返回真正可达的站格；全不可达就返回空，
                    # 不能再回落到“看起来可站”的格子上白撞。
                    return [c for c in cands
                            if service.plan_astar(map_obj, me, c,
                                                  allow_destroy=True, max_break_cost=6)]
            except Exception:  # noqa: BLE001 - A* 不可用时退回距离排序
                pass
        return cands

    def _adjacent_stand(self, map_name: str, tile: Tuple[int, int],
                        exclude: Optional[set] = None) -> Optional[Tuple[int, int]]:
        """返回目标格附近「真实可站」的正交 4 邻格（不返回斜角）。"""
        stands = self._adjacent_stands(map_name, tile, exclude=exclude)
        return stands[0] if stands else None
