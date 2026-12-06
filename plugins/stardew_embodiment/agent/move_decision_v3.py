# -*- coding: utf-8 -*-
"""MoveDecision v3 运行时：11 通道自我中心观测 + ONNX 逐格推理 + 真实 A* 兜底。

训练侧在 `train/real_env_2d_v3.py`；这里只做推理与执行，不训练。
没有 ONNX（未训练/未配置）时不假装有模型：`available=False`，执行器自动退回 Mod 的 A*。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from .grid_world import MapGrid
from .rest_client import StardewRestClient, StardewRestError
from .world_data import WorldData

ACTION_UP, ACTION_RIGHT, ACTION_DOWN, ACTION_LEFT = 0, 1, 2, 3
ACTION_BREAK, ACTION_INTERACT, ACTION_WAIT = 4, 5, 6
ACTION_NAMES = {0: "up", 1: "right", 2: "down", 3: "left", 4: "break", 5: "interact", 6: "wait"}
DIR_VEC = {0: (0, -1), 1: (1, 0), 2: (0, 1), 3: (-1, 0)}
WINDOW = 21


@dataclass
class StepResult:
    action: int
    moved: bool
    pos: Tuple[int, int]
    message: str = ""
    stuck: bool = False


class MoveDecisionV3Service:
    """11 通道 ONNX 策略；缺失时给出 available=False。"""

    def __init__(self, world: WorldData, onnx_path: Optional[str] = None, mode: str = "hybrid") -> None:
        self.world = world
        self.mode = (mode or "hybrid").lower()
        self.onnx_path = onnx_path or ""
        self.session = None
        self.input_names: List[str] = []
        self._load(onnx_path)

    def _load(self, path: Optional[str]) -> None:
        if not path:
            return
        try:
            import onnxruntime as ort
            self.session = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
            self.input_names = [i.name for i in self.session.get_inputs()]
        except Exception:  # noqa: BLE001 - 模型不可用就退回 A*
            self.session = None
            self.onnx_path = ""

    @property
    def available(self) -> bool:
        return self.session is not None

    # ---------------- 观测 ----------------
    @staticmethod
    def build_flags(grid: MapGrid, x: int, y: int, goal: Optional[Tuple[int, int]],
                    waypoint: Optional[Tuple[int, int]], allow_destroy: bool, max_break_cost: float,
                    tracking: bool, entering_portal: bool) -> np.ndarray:
        def norm(dx: int, dy: int) -> Tuple[float, float]:
            return max(-1.0, min(1.0, dx / 10.0)), max(-1.0, min(1.0, dy / 10.0))

        wdx, wdy = norm(waypoint[0] - x, waypoint[1] - y) if waypoint else (0.0, 0.0)
        gdx, gdy = norm(goal[0] - x, goal[1] - y) if goal else (0.0, 0.0)
        return np.asarray([
            1.0 if allow_destroy else 0.0,
            float(max_break_cost) / 5.0,
            1.0 if tracking else 0.0,
            1.0 if entering_portal else 0.0,
            wdx, wdy, gdx, gdy,
        ], dtype=np.float32)

    def _observe(self, grid: MapGrid, full: np.ndarray, x: int, y: int, flags: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
        obs = grid.window(full, x, y, WINDOW)
        return obs[None, ...].astype(np.float32), flags[None, :]

    def _mask(self, grid: MapGrid, x: int, y: int, hazard: Iterable[Tuple[int, int]],
              allow_destroy: bool, max_break_cost: float) -> np.ndarray:
        hazard_set = set(hazard)
        mask = np.ones(7, dtype=bool)
        for a in (0, 1, 2, 3):
            dx, dy = DIR_VEC[a]
            nx, ny = x + dx, y + dy
            ok = grid.walkable(nx, ny) and (nx, ny) not in hazard_set
            mask[a] = ok
        if not allow_destroy:
            mask[ACTION_BREAK] = False
        else:
            front = [(x + DIR_VEC[a][0], y + DIR_VEC[a][1]) for a in (0, 1, 2, 3)]
            mask[ACTION_BREAK] = any(
                grid.in_bounds(fx, fy) and float(grid.destructible[fy, fx]) > 0
                and float(grid.break_cost[fy, fx]) <= max_break_cost
                for fx, fy in front
            )
        mask[ACTION_INTERACT] = bool(
            any(grid.in_bounds(x + DIR_VEC[a][0], y + DIR_VEC[a][1])
                and float(grid.interactable[y + DIR_VEC[a][1], x + DIR_VEC[a][0]]) > 0 for a in (0, 1, 2, 3))
        )
        mask[ACTION_WAIT] = True
        if not mask[:4].any() and not mask[ACTION_BREAK]:
            mask[ACTION_WAIT] = True
        return mask

    def select(self, grid: MapGrid, x: int, y: int, goal: Optional[Tuple[int, int]],
               waypoint: Optional[Tuple[int, int]], flags: np.ndarray,
               hazard: Iterable[Tuple[int, int]] = (), allow_destroy: bool = False,
               max_break_cost: float = 0.0) -> Tuple[int, float]:
        """返回 (action, logit_margin)；无模型时返回 (-1, 0)。"""
        if not self.available:
            return -1, 0.0
        full = getattr(self, "_full_cache", None)
        if full is None:
            full = grid.build_11ch()
            self._full_cache = full
        obs, fl = self._observe(grid, full, x, y, flags)
        feed = {self.input_names[0]: obs, self.input_names[1]: fl} if len(self.input_names) >= 2 else {self.input_names[0]: obs}
        logits = self.session.run(None, feed)[0][0]
        mask = self._mask(grid, x, y, hazard, allow_destroy, max_break_cost)
        masked = np.where(mask, logits, -1e9)
        action = int(np.argmax(masked))
        margin = float(np.sort(masked)[-1] - np.sort(masked)[-2]) if masked.size > 1 else 0.0
        return action, margin

    def clear_cache(self) -> None:
        self._full_cache = None


class MoveDecisionRunnerV3:
    """把模型动作落到真实游戏：/step 逐格、撞墙熔断、A* 兜底。"""

    def __init__(self, rest: StardewRestClient, world: WorldData, service: MoveDecisionV3Service,
                 max_steps: int = 220, fallback_after_stuck: int = 3) -> None:
        self.rest = rest
        self.world = world
        self.service = service
        self.max_steps = max_steps
        self.fallback_after_stuck = fallback_after_stuck
        self.heatmap: Dict[str, np.ndarray] = {}

    def _heat(self, grid: MapGrid) -> np.ndarray:
        heat = self.heatmap.get(grid.name)
        if heat is None or heat.shape != (grid.height, grid.width):
            heat = np.zeros((grid.height, grid.width), dtype=np.float32)
            self.heatmap[grid.name] = heat
        return heat

    def _meta(self) -> Dict[str, Any]:
        return dict((self.rest.state().get("meta") or {}))

    def walk(self, grid: MapGrid, target: Tuple[int, int], *, goal: Optional[Tuple[int, int]] = None,
             allow_destroy: bool = False, max_break_cost: float = 0.0,
             hazard: Iterable[Tuple[int, int]] = (), on_progress: Optional[Any] = None) -> Dict[str, Any]:
        """逐格走到 target（或贴到旁边）；返回 {ok, steps, reason, fallback}。"""
        goal = goal or target
        hazard = list(hazard)
        heat = self._heat(grid)
        steps = 0
        stuck = 0
        used_model = 0
        start = time.time()
        while steps < self.max_steps:
            meta = self._meta()
            player = meta.get("player") or {}
            x, y = int(player.get("tile_x") or 0), int(player.get("tile_y") or 0)
            if max(abs(x - target[0]), abs(y - target[1])) <= 0:
                return {"ok": True, "steps": steps, "reason": "arrived", "model_steps": used_model}
            path = grid.astar((x, y), target, allow_destroy=allow_destroy, max_break_cost=max_break_cost, forbid=hazard)
            waypoint = path[min(6, len(path) - 1)] if path else None
            if path is None:
                return {"ok": False, "steps": steps, "reason": "unreachable", "model_steps": used_model}
            if self.service.available:
                flags = MoveDecisionV3Service.build_flags(
                    grid, x, y, goal, waypoint, allow_destroy, max_break_cost,
                    tracking=False, entering_portal=False,
                )
                action, margin = self.service.select(
                    grid, x, y, goal, waypoint, flags, hazard=hazard,
                    allow_destroy=allow_destroy, max_break_cost=max_break_cost,
                )
                used_model += 1
            else:
                action = -1
            if action < 0:
                # 无模型：交给 Mod 的 A* 一次到位
                return self._move_to(target)
            if action == ACTION_WAIT:
                time.sleep(0.15)
                steps += 1
                continue
            if action == ACTION_BREAK:
                done = self._use_tool(grid, x, y, "pickaxe" if _front_has_stone(grid, x, y) else "axe")
                steps += 1
                if not done:
                    stuck += 1
            elif action == ACTION_INTERACT:
                done = self._interact_front(grid, x, y)
                steps += 1
                if not done:
                    stuck += 1
            else:
                ok = self._step(action)
                steps += 1
                if ok:
                    stuck = 0
                    nx, ny = x + DIR_VEC[action][0], y + DIR_VEC[action][1]
                    if 0 <= nx < grid.width and 0 <= ny < grid.height:
                        heat[ny, nx] = min(1.0, float(heat[ny, nx]) + 0.34)
                else:
                    stuck += 1
            # 足迹衰减
            heat *= 0.99
            if stuck >= self.fallback_after_stuck:
                return self._move_to(target)
            if on_progress and steps % 5 == 0:
                on_progress(f"模型逐格移动 {steps} 步，目标 {target}")
            if time.time() - start > 120:
                return self._move_to(target)
        return {"ok": False, "steps": steps, "reason": "max_steps", "model_steps": used_model}

    # ---------------- 原子动作 ----------------
    def _step(self, action: int) -> bool:
        try:
            resp = self.rest.step(action)
        except StardewRestError:
            return False
        return bool(resp.get("ok"))

    def _use_tool(self, grid: MapGrid, x: int, y: int, tool: str) -> bool:
        front = self._front_tile(grid, x, y)
        if not front:
            return False
        try:
            resp = self.rest.command("use_tool", {"tool": tool, "x": front[0], "y": front[1], "times": 3}, timeout=120.0)
        except StardewRestError:
            return False
        return bool(resp.get("ok"))

    def _interact_front(self, grid: MapGrid, x: int, y: int) -> bool:
        front = self._front_tile(grid, x, y)
        if not front:
            return False
        try:
            resp = self.rest.command("interact", {"x": front[0], "y": front[1]}, timeout=120.0)
        except StardewRestError:
            return False
        return bool(resp.get("ok"))

    @staticmethod
    def _front_tile(grid: MapGrid, x: int, y: int) -> Optional[Tuple[int, int]]:
        for a in (0, 1, 2, 3):
            fx, fy = x + DIR_VEC[a][0], y + DIR_VEC[a][1]
            if grid.in_bounds(fx, fy) and (float(grid.interactable[fy, fx]) > 0 or float(grid.destructible[fy, fx]) > 0):
                return (fx, fy)
        return None

    def _move_to(self, target: Tuple[int, int]) -> Dict[str, Any]:
        try:
            resp = self.rest.command("move_to", {"x": int(target[0]), "y": int(target[1])}, timeout=180.0)
        except StardewRestError as exc:
            return {"ok": False, "steps": 0, "reason": str(exc), "fallback": True}
        return {"ok": bool(resp.get("ok")), "steps": 0, "reason": str(resp.get("result") or "")[:160],
                "fallback": True}


def _front_has_stone(grid: MapGrid, x: int, y: int) -> bool:
    for a in (0, 1, 2, 3):
        fx, fy = x + DIR_VEC[a][0], y + DIR_VEC[a][1]
        if grid.in_bounds(fx, fy) and float(grid.destructible[fy, fx]) > 0:
            # 用真实的 break_cost 粗分：石头/杂草 1，树 3+ → 树用斧头
            return float(grid.break_cost[fy, fx]) <= 2.0
    return False
