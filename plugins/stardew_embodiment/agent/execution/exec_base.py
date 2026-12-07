# -*- coding: utf-8 -*-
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
        self.move_service = None    # 旧 v2 服务（保留兼容）
        self.move_v3 = None         # MoveDecisionRunnerV3（11 通道 ONNX）
        self.travel_md = None       # TravelMD（MD 走到入口 + cross_warp 换图）

    def bind_move(self, runner: Any) -> None:
        """插件/测试统一入口：接入 MD 移动与跨图（模组内部寻路已禁用，必须有它）。"""
        self.move_v3 = runner
        try:
            from ..travel_md import TravelMD

            self.travel_md = TravelMD(self.rest, self.world, runner.service, runner)
        except Exception:  # noqa: BLE001
            self.travel_md = None

    # ---------------- 基础 ----------------
    def _meta(self) -> Dict[str, Any]:
        return dict((self.rest.state().get("meta") or {}))

    def _player(self, meta: Dict[str, Any]) -> Dict[str, Any]:
        return dict(meta.get("player") or {})

    def _pos(self, meta: Dict[str, Any]) -> Tuple[int, int]:
        p = self._player(meta)
        return int(p.get("tile_x") or 0), int(p.get("tile_y") or 0)

    def _map(self, meta: Dict[str, Any]) -> str:
        return str(self._player(meta).get("location") or "")

    def _menu(self, meta: Dict[str, Any]) -> Dict[str, Any]:
        return dict(meta.get("menu") or {})

    def _complex_menu(self, meta: Dict[str, Any]) -> Optional[str]:
        menu = self._menu(meta)
        if not menu or not menu.get("type"):
            return None
        name = str(menu.get("type") or "")
        if any(h.lower() in name.lower() for h in COMPLEX_MENU_HINTS):
            return name
        return None

    def _wait_idle(self, timeout: float = 20.0) -> bool:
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
                # 只推一次界面，然后重试一次；再失败就交给上层，不在这里连刷
                try:
                    self.rest.command("force_clear_ui", {}, timeout=30.0)
                except StardewRestError:
                    try:
                        self.rest.command("dialogue", {}, timeout=60.0)
                    except StardewRestError:
                        pass
                last = resp
                time.sleep(0.6)
                continue
            if not resp.get("ok") and any(h in result for h in BUSY_HINTS) and attempt < retries:
                last = resp
                time.sleep(1.0 + attempt)
                continue
            return resp
        return last or {"ok": False, "result": "动作重试耗尽"}

    def _travel(self, dest_map: str, result: ExecResult, progress: Optional[ProgressFn]) -> bool:
        if not dest_map:
            return False
        if self._map(self._meta()) == dest_map:
            result.travel_legs.append(dest_map)
            return True
        if progress:
            progress(f"正前往 {dest_map}")
        # 人在矿层里：先走真实出口回地面，否则 TravelMD 找不到矿洞出口。
        cur_now = self._map(self._meta())
        if cur_now.startswith(("UndergroundMine", "MineShaft")) and not dest_map.startswith(("UndergroundMine", "MineShaft")):
            try:
                from ..mine_task import MineTask

                MineTask(executor=self, world=self.world, rest=self.rest,
                         target_floor=0, game_hours=0.1)._leave(ExecResult(mode="travel_leave"))
            except Exception:  # noqa: BLE001
                try:
                    self.rest.command("leave_mine", {}, timeout=180.0)
                except StardewRestError:
                    pass
        # 模组内部寻路已禁用 → 跨图一律走 TravelMD（MD 走到真实入口 + cross_warp 触发）
        nav = getattr(self, "travel_md", None)
        if nav is None:
            result.message = "跨图需要 MoveDecision（executor.move_v3 未接入），已拒绝走模组内部寻路"
            return False
        # 模组同一时刻只允许一个动作：跨图前先等它空闲，否则 cross_warp 会被"上一个动作还在执行"拒掉
        self._wait_idle(30.0)
        res = nav.travel(dest_map)
        result.steps += 1
        result.travel_legs.extend(list(res.get("legs") or [dest_map]))
        if res.get("ok") and self._map(self._meta()) == dest_map:
            return True
        result.message = f"MD 跨图 {dest_map} 未到达（当前 {self._map(self._meta())}）：{str(res.get('reason'))[:160]}"
        return False

    def _walk_to(self, tile: Tuple[int, int], result: ExecResult, progress: Optional[ProgressFn]) -> bool:
        x, y = int(tile[0]), int(tile[1])

        # 跨图刚落地时 /state 可能还是上一张图的坐标（实测出现过起点 (40,0)、规划 200 格假路线）。
        # 这里先等坐标落到当前地图合法范围内，越界就明确失败，不再瞎走。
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
        # 有 MD v3 模型就逐格推理；没有就走 Mod 的 A*
        if self.move_v3 is not None and getattr(self.move_v3.service, "available", False) and self.world is not None:
            try:
                cur_map = self._map(self._meta())
                # 优先用游戏实时地图（/world/location）：存档快照会过期（新长出的树/石头/NPC）。
                payload = None
                try:
                    payload = self.rest.location_cached(cur_map, 3.0)
                except StardewRestError:
                    payload = None
                map_obj = self.move_v3.service.load_map(
                    payload or self.world.map_payload(cur_map), cur_map
                )
                if map_obj is not None:
                    # 允许模型破障（不然它永远不会选 BREAK）：预算 5，覆盖石头/树枝/杂草
                    walk = self.move_v3.walk(
                        map_obj, (x, y), goal=(x, y),
                        allow_destroy=True, max_break_cost=5,
                        on_progress=progress,
                    )
                    result.steps += int(walk.get("steps") or 0)
                    if walk.get("ok"):
                        return True
                    result.message = f"MD v3 走到 ({x},{y}) 失败({walk.get('reason')})，已用 A* 兜底"
            except Exception as exc:  # noqa: BLE001
                result.message = f"MD v3 异常，回退 A*：{exc}"
        resp = self._command("move_to", {"x": x, "y": y}, timeout=120.0)
        result.steps += 1
        if not resp.get("ok"):
            result.message = f"move_to ({x},{y}): {str(resp.get('result'))[:200]}"
            return False
        return True

    def _find_entity(self, meta: Dict[str, Any], kind: str, name: str) -> Optional[Dict[str, Any]]:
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
        # 当前地图的 npcs 只列本图角色；NPC 在别的地图时去全局实时索引里找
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
               max_rounds: int = 6) -> bool:
        """追踪动态实体：每轮重读实时坐标 → MD 走过去 → 再重读，贴近到 1 格才算追到。

        不再用 Mod 的 /track_npc：它走模组内部寻路（已禁用），而且坐标不刷新，
        NPC 一边走一边追会一直差一格。
        """
        if not name:
            return False
        if progress:
            progress(f"追上 {name}（每轮重读实时坐标）")
        for round_i in range(max_rounds):
            meta = self._meta()
            ent = self._find_entity(meta, kind, name)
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
            stand = self._adjacent_stand(emap, tile) if emap == self._map(meta) else None
            if stand is None:
                # 1~2 格内没有可站格（例如宠物趴在床上）：不往它身上走，直接尝试交互
                if progress:
                    progress(f"{name} 在 {emap}{tile}，周围没有可站格，直接尝试交互")
                break
            if progress:
                progress(f"{name} 在 {emap}{tile}（第 {round_i + 1} 轮），走到旁边 {stand}")
            self._walk_to(stand, result, progress)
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
                return ent
        return None

    def _apply_owner(self, wt: WTOutputV2, result: ExecResult) -> ExecResult:
        """到达后归主 LLM 管的步骤（对话/商店/节日…）必须挂起，不能标成完成。"""
        if wt.arrival_action.execution_owner == "escalate_main_llm":
            result.needs_escalation = True
            result.escalation_reason = (
                wt.arrival_action.escalation_reason
                or (wt.needs_escalation or {}).get("reason")
                or "已到达，接下来需要主 LLM 决策"
            )
            result.ok = True
        return result

    def _adjacent_stand(self, map_name: str, tile: Tuple[int, int]) -> Optional[Tuple[int, int]]:
        """返回目标格附近「真实可站」的格子（优先 1 格，其次 2 格半径）。

        必须用 /world/location 的真实 passability：床、桌子这些家具在 objects 里看不到，
        只看 objects 会算出"走到床边"其实走不进去，于是每轮重试、看起来卡死。
        """
        try:
            payload = self.rest.location_cached(map_name, 3.0)
        except StardewRestError:
            return None
        if not payload:
            return None
        width = int(payload.get("width") or 0)
        height = int(payload.get("height") or 0)
        if not (width and height):
            return None
        grid = payload.get("passability")
        blocked = set()
        for obj in payload.get("objects") or []:
            try:
                blocked.add((int(obj.get("x")), int(obj.get("y"))))
            except (TypeError, ValueError):
                continue

        def standable(x: int, y: int) -> bool:
            if not (0 <= x < width and 0 <= y < height):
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

        # 固定顺序（下/左/右/上，再扩到半径 2），不按"离玩家近"排序：
        # 否则玩家每动一步候选就翻面，会在两个点之间来回走。
        for dx, dy in ((0, 1), (-1, 0), (1, 0), (0, -1)):
            cand = (tile[0] + dx, tile[1] + dy)
            if standable(*cand):
                return cand
        for dy in range(-1, 2):
            for dx in range(-1, 2):
                if max(abs(dx), abs(dy)) != 1:
                    continue
                cand = (tile[0] + dx, tile[1] + dy)
                if standable(*cand):
                    return cand
        for radius in (2,):
            for dy in range(-radius, radius + 1):
                for dx in range(-radius, radius + 1):
                    if max(abs(dx), abs(dy)) != radius:
                        continue
                    cand = (tile[0] + dx, tile[1] + dy)
                    if standable(*cand):
                        return cand
        return None
