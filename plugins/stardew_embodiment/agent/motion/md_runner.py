"""MoveDecisionRunnerV3：把模型/前置决策落到真实游戏（/step、破障、A* 兜底、walk_path）。"""
from __future__ import annotations

import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np

from .. import md_obs_v3
from ..rest_client import StardewRestClient, StardewRestError
from ..world_data import WorldData
from .md_service import (
    ACTION_BREAK,
    ACTION_INTERACT,
    ACTION_NAMES,
    DIR_VEC,
    MoveDecisionV3Service,
)

class MoveDecisionRunnerV3:
    """把模型动作落到真实游戏：/step 逐格、撞墙熔断、A* 兜底。"""

    def __init__(self, rest: StardewRestClient, world: WorldData, service: MoveDecisionV3Service,
                 max_steps: int = 400, fallback_after_stuck: int = 3) -> None:
        self.rest = rest
        self.world = world
        self.service = service
        self.max_steps = max_steps
        self.fallback_after_stuck = fallback_after_stuck
        self.heatmaps: Dict[str, np.ndarray] = {}
        self._cleared: set = set()
        self._break_marks: Dict[Tuple[int, int], int] = {}
        self.blocked_overlay: Dict[str, set] = {}

    def _heat(self, map_obj: Any) -> np.ndarray:
        key = str(map_obj.name)
        heat = self.heatmaps.get(key)
        if heat is None or heat.shape != (map_obj.height, map_obj.width):
            heat = np.zeros((map_obj.height, map_obj.width), dtype=np.float32)
            self.heatmaps[key] = heat
        return heat

    def _meta(self) -> Dict[str, Any]:
        return dict((self.rest.state().get("meta") or {}))

    def plan_tiles(self, map_obj: Any, start: Tuple[int, int], goal: Tuple[int, int],
                   limit: int = 200, *, allow_destroy: bool = False, max_break_cost: int = 0,
                   hazard: Iterable[Tuple[int, int]] = (), intended: Iterable[Tuple[int, int]] = (),
                   heat: Optional[np.ndarray] = None) -> List[Tuple[int, int]]:
        """把整条路径的模型决策**一次性前置算完**，返回格子序列。"""
        hazard_set = set(tuple(int(v) for v in p) for p in hazard)
        intended_set = set(tuple(int(v) for v in p) for p in intended)
        if heat is None:
            heat = self._heat(map_obj)
        sim = (int(start[0]), int(start[1]))
        goal_t = (int(goal[0]), int(goal[1]))
        out: List[Tuple[int, int]] = []
        path = self.service.plan_astar(map_obj, sim, goal_t, allow_destroy,
                                       int(max_break_cost), forbid=hazard_set)
        if path is None:
            return out
        visited = {sim}
        step_cap = min(max(1, int(limit)), 3 * max(1, len(path)) + 8)
        for i in range(step_cap):
            if sim == goal_t:
                break
            if i % 16 == 0 or not path:
                path = self.service.plan_astar(map_obj, sim, goal_t, allow_destroy,
                                               int(max_break_cost), forbid=hazard_set)
                if path is None:
                    break
            waypoint = md_obs_v3.project_lookahead_waypoint(path, sim, radius=6)
            action, _margin, mask = self.service.select(
                map_obj, sim, goal_t, waypoint, intended_set, hazard_set, heat,
                allow_destroy=allow_destroy, max_break_cost=max_break_cost,
            )
            if action < 0 or action not in (0, 1, 2, 3) or mask[action] <= 0.5:
                break
            nx, ny = sim[0] + DIR_VEC[action][0], sim[1] + DIR_VEC[action][1]
            if not (0 <= nx < map_obj.width and 0 <= ny < map_obj.height) or not bool(map_obj.passable[ny, nx]):
                break
            if (nx, ny) in visited:
                break
            visited.add((nx, ny))
            heat *= 0.9
            heat[ny, nx] += 1.0
            sim = (nx, ny)
            out.append(sim)
            if path and (sim not in path[max(0, i - 2): i + 10]):
                path = self.service.plan_astar(map_obj, sim, goal_t, allow_destroy,
                                               int(max_break_cost), forbid=hazard_set)
        return out

    def walk(self, map_obj: Any, target: Tuple[int, int], *, goal: Optional[Tuple[int, int]] = None,
             allow_destroy: bool = False, max_break_cost: int = 0,
             hazard: Iterable[Tuple[int, int]] = (), batch: int = 200,
             on_progress: Optional[Any] = None) -> Dict[str, Any]:
        """决策全部前置 + 一次连续执行：模型一次规划整段，Mod 按格驱动走完。"""
        self._cleared = set()
        self._break_marks = {}
        goal_t = tuple(int(v) for v in (goal or target))
        try:
            gx, gy = goal_t
            if not (0 <= gx < map_obj.width and 0 <= gy < map_obj.height) or not bool(map_obj.passable[gy, gx]):
                best = None
                for dy in range(-3, 4):
                    for dx in range(-3, 4):
                        tx, ty = gx + dx, gy + dy
                        if not (0 <= tx < map_obj.width and 0 <= ty < map_obj.height):
                            continue
                        if not bool(map_obj.passable[ty, tx]):
                            continue
                        d = abs(dx) + abs(dy)
                        if best is None or d < best[0]:
                            best = (d, (tx, ty))
                if best is not None:
                    goal_t = best[1]
        except Exception:
            pass
        hazard_set = set(tuple(int(v) for v in p) for p in hazard)
        intended = {tuple(int(v) for v in target)} if tuple(int(v) for v in target) in set(map_obj.portals) else set()
        if not hazard_set:
            hazard_set = {tuple(int(v) for v in p) for p in map_obj.portals
                          if tuple(int(v) for v in p) not in intended}
        heat = self._heat(map_obj)
        heat[...] = 0.0
        overlay = self.blocked_overlay.setdefault(str(map_obj.name), set())
        overlay.clear()
        steps = 0
        stuck = 0
        used_model = 0
        replans = 0
        started = time.time()
        meta0 = self._meta()
        p0 = meta0.get("player") or {}
        m0 = meta0.get("menu") or {}
        if p0.get("event_up") or m0.get("type"):
            return {"ok": False, "steps": 0, "reason": f"ui_blocked:{m0.get('type') or 'event'}",
                    "model_steps": 0}
        start_loc = str(((self._meta().get("player") or {}).get("location")) or "")
        recent: List[Tuple[int, int]] = []
        overlaid: set = set()
        while steps < self.max_steps:
            meta = self._meta()
            player = meta.get("player") or {}
            px, py = int(player.get("tile_x") or 0), int(player.get("tile_y") or 0)

            cur = (px, py)
            recent.append(cur)
            if len(recent) > 12:
                recent.pop(0)
            if recent.count(cur) >= 3 and cur not in overlaid:
                overlaid.add(cur)
                overlay.add(cur)
                if on_progress:
                    on_progress(f"{cur} 反复经过，只把这一格标为软障碍改道")
                recent.clear()
            cur_loc = str(player.get("location") or "")
            if cur_loc and start_loc and cur_loc != start_loc:
                return {"ok": True, "steps": steps, "reason": "portal_entered",
                        "model_steps": used_model, "location": cur_loc}
            if (px, py) == goal_t:
                overlay.clear()
                return {"ok": True, "steps": steps, "reason": "arrived",
                        "model_steps": used_model, "replans": replans}
            hazard_all = set(hazard_set) | overlay
            if not self.service.plan_astar(map_obj, (px, py), goal_t, allow_destroy,
                                           int(max_break_cost), forbid=hazard_all):
                return {"ok": False, "steps": steps, "reason": "unreachable", "model_steps": used_model}
            tiles = self.plan_tiles(map_obj, (px, py), goal_t, limit=batch,
                                    allow_destroy=allow_destroy, max_break_cost=max_break_cost,
                                    hazard=hazard_all, intended=intended, heat=heat)
            if tiles:
                astar_path = self.service.plan_astar(map_obj, (px, py), goal_t, allow_destroy,
                                                     int(max_break_cost), forbid=hazard_all)
                if astar_path:
                    if tiles[-1] not in astar_path:
                        if on_progress:
                            on_progress(f"模型路线偏离（{tiles[-1]} 不在 A* 主线），改用 A* 前缀")
                        tiles = astar_path[1:len(tiles) + 1]
            if not tiles:
                path = self.service.plan_astar(map_obj, (px, py), goal_t, allow_destroy,
                                               int(max_break_cost), forbid=hazard_all)
                waypoint = md_obs_v3.project_lookahead_waypoint(path, (px, py), radius=6)
                action, margin, mask = self.service.select(
                    map_obj, (px, py), goal_t, waypoint, intended, hazard_all, heat,
                    allow_destroy=allow_destroy, max_break_cost=max_break_cost,
                )
                if action < 0:
                    return {
                    "ok": False, "steps": steps, "reason": "stuck_no_fallback",
                    "model_steps": used_model,
                }
                if on_progress:
                    on_progress(f"单步 {ACTION_NAMES.get(action)} margin={margin:.2f}")
                if action == ACTION_BREAK:
                    front = self._front_tile(map_obj, px, py, goal_t)
                    if front is not None and front in self._cleared:
                        overlay.add(front)
                        stuck += 1
                        self._break_marks[front] = self._break_marks.get(front, 0) + 1
                        if on_progress:
                            on_progress(f"{front} 已清过仍被判障碍，标记硬障碍绕开")
                        if self._break_marks[front] >= 2:
                            allow_destroy = False
                            max_break_cost = 0
                            if on_progress:
                                on_progress("同格反复破障，本轮改为只绕路（关闭破障）")
                        if stuck >= 8:
                            return {"ok": False, "steps": steps,
                                    "reason": f"反复撞 {front} 无法通过（已关破障仍无路）",
                                    "model_steps": used_model}
                        continue
                    ok, cleared = self._use_tool(map_obj, px, py, int(max_break_cost), goal_t)
                    steps += 1
                    if cleared and front is not None:
                        map_obj.destructible[front[1], front[0]] = False
                        map_obj.interactable[front[1], front[0]] = False
                        map_obj.break_cost[front[1], front[0]] = 0.0
                        map_obj.passable[front[1], front[0]] = True
                        self._cleared.add(front)
                        stuck = 0
                        try:
                            self.world.mark_dirty(str(map_obj.name))
                        except Exception:
                            pass
                        if on_progress:
                            on_progress(f"破障成功 {front}")
                    else:
                        stuck += 1
                        if front is not None and (not ok or stuck >= 2):
                            overlay.add(front)
                            if on_progress:
                                on_progress(f"破障未清空 {front}，标记为硬障碍绕开")
                elif action == ACTION_INTERACT:
                    steps += 1
                    ok = self._interact_front(map_obj, px, py)
                    stuck = 0 if ok else stuck + 1
                else:
                    time.sleep(0.1)
                    steps += 1
                if stuck >= self.fallback_after_stuck:
                    return {
                    "ok": False, "steps": steps, "reason": "stuck_no_fallback",
                    "model_steps": used_model,
                }
                continue
            used_model += len(tiles)
            replans += 1
            if on_progress:
                on_progress(f"前置决策 {len(tiles)} 格（{px},{py}→{goal_t}），连续执行")
            try:
                try:
                    self.rest.get("/cancel", timeout=5.0)
                except StardewRestError:
                    pass
                ack = self.rest.walk_path(tiles, timeout=max(60.0, 1.2 * len(tiles) + 30.0))
                ok = bool(ack.get("ok"))
                msg = str(ack.get("result") or "")
                if not ok and "还在执行" in msg:
                    deadline = time.time() + 20.0
                    while time.time() < deadline:
                        time.sleep(1.0)
                        try:
                            self.rest.get("/cancel", timeout=5.0)
                        except StardewRestError:
                            pass
                        ack = self.rest.walk_path(tiles, timeout=max(60.0, 1.2 * len(tiles) + 30.0))
                        ok = bool(ack.get("ok"))
                        msg = str(ack.get("result") or "")
                        if ok or "还在执行" not in msg:
                            break
            except StardewRestError as exc:
                ok, msg = False, str(exc)
            steps += len(tiles)
            after = (self._meta().get("player") or {})
            ax, ay = int(after.get("tile_x") or px), int(after.get("tile_y") or py)
            after_loc = str(after.get("location") or "")
            if after_loc and start_loc and after_loc != start_loc:
                return {"ok": True, "steps": steps, "reason": "portal_entered",
                        "model_steps": used_model, "location": after_loc}
            if ok and (ax, ay) == goal_t:
                overlay.clear()
                return {"ok": True, "steps": steps, "reason": "arrived",
                        "model_steps": used_model, "replans": replans}
            if ok:
                continue
            if any(h in msg for h in ("出现界面", "剧情", "对话框")):
                return {"ok": False, "steps": steps, "reason": "ui_blocked:walk",
                        "model_steps": used_model}
            moved = abs(ax - px) + abs(ay - py)
            if moved == 0:
                if tiles and tuple(tiles[0]) != goal_t:
                    overlay.add(tuple(tiles[0]))
                stuck += 1
            else:
                stuck = 0
                if "只走到" in msg or "没有走到" in msg:
                    blocked_next = None
                    for i, t in enumerate(tiles):
                        if (int(t[0]), int(t[1])) == (ax, ay):
                            if i + 1 < len(tiles):
                                blocked_next = (int(tiles[i + 1][0]), int(tiles[i + 1][1]))
                            break
                    if blocked_next and blocked_next != goal_t:
                        overlay.add(blocked_next)
                        if on_progress:
                            on_progress(f"前方 {blocked_next} 走不过去，标记软障碍改道")
            if on_progress:
                on_progress(f"执行中断于 ({ax},{ay})：{msg[:60]}")
            if stuck >= self.fallback_after_stuck:
                return {
                    "ok": False, "steps": steps, "reason": "stuck_no_fallback",
                    "model_steps": used_model,
                }
            if time.time() - started > 600:
                return {
                    "ok": False, "steps": steps, "reason": "stuck_no_fallback",
                    "model_steps": used_model,
                }
        return {"ok": False, "steps": steps,
                "reason": f"max_steps({self.max_steps})，最后位置 {recent[-3:] if recent else '?'}",
                "model_steps": used_model}

    def _step(self, action: int) -> Tuple[bool, str]:
        try:
            resp = self.rest.step(action)
        except StardewRestError as exc:
            return False, str(exc)
        return bool(resp.get("ok")), str(resp.get("result") or resp.get("error") or "")

    @staticmethod
    def _front_tile(map_obj: Any, x: int, y: int,
                    goal: Optional[Tuple[int, int]] = None) -> Optional[Tuple[int, int]]:
        """选「该破/该交互」的那一格：优先朝目标方向的那一个，而不是第一个碰到的。"""
        cands: List[Tuple[int, int]] = []
        for a in (0, 1, 2, 3):
            fx, fy = x + DIR_VEC[a][0], y + DIR_VEC[a][1]
            if 0 <= fx < map_obj.width and 0 <= fy < map_obj.height:
                if bool(map_obj.destructible[fy, fx]) or bool(map_obj.interactable[fy, fx]):
                    cands.append((fx, fy))
        if not cands:
            return None
        if goal is not None:
            gx, gy = int(goal[0]), int(goal[1])
            cands.sort(key=lambda p: abs(p[0] - gx) + abs(p[1] - gy))
        return cands[0]

    def _use_tool(self, map_obj: Any, x: int, y: int, max_break_cost: int,
                  goal: Optional[Tuple[int, int]] = None) -> Tuple[bool, bool]:
        """返回 (是否执行成功, 目标是否被清除)。"""
        front = self._front_tile(map_obj, x, y, goal)
        if not front:
            return False, False
        meta = self._meta()
        player = meta.get("player") or {}
        menu = meta.get("menu") or {}
        if player.get("event_up") or menu.get("type"):
            return False, False
        tool = MoveDecisionV3Service.tool_for_tile(map_obj, front[0], front[1])
        times = 10 if tool == "axe" else 4
        try:
            resp = self.rest.command("use_tool", {"tool": tool, "x": front[0], "y": front[1], "times": times},
                                     timeout=180.0)
        except StardewRestError:
            return False, False
        msg = str(resp.get("result") or "")
        ok = bool(resp.get("ok"))
        cleared = ("变为“空地”" in msg) or ("变为\"空地\"" in msg) or ("已清除" in msg)
        if not cleared and "变为" in msg and "空地" in msg:
            cleared = True
        return ok, cleared

    def _interact_front(self, map_obj: Any, x: int, y: int) -> bool:
        front = self._front_tile(map_obj, x, y)
        if not front:
            return False
        try:
            resp = self.rest.command("interact", {"x": front[0], "y": front[1]}, timeout=120.0)
        except StardewRestError:
            return False
        return bool(resp.get("ok"))
