# -*- coding: utf-8 -*-
"""真实地图网格：碰撞 / 可交互 / 可破坏代价 / 真实连接点，以及 MD v3 的 11 通道整图与自我中心窗口。

所有格数据来自 Mod 导出的 /world/location（或 datasets/real_world/maps/*.json），不在这里造地图。
"""
from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np

Cell = Tuple[int, int]

# 真实游戏的破坏代价（工具挥动次数近似）：来自物体/地形类型，而不是猜测坐标。
BREAK_COST: Dict[str, float] = {
    "stone": 1.0,
    "weeds": 1.0,
    "twig": 1.0,
    "bush": 1.0,
    "tree": 3.0,
    "resourceclump": 4.0,
    "boulder": 4.0,
}


def _norm(name: str) -> str:
    return "".join(ch for ch in (name or "").lower() if ch.isalnum())


@dataclass
class MapGrid:
    name: str
    width: int
    height: int
    passable: np.ndarray            # (H,W) bool 真实可站
    touch_warp: np.ndarray          # (H,W) bool 踩上去会切图
    closed_door: np.ndarray         # (H,W) bool
    interactable: np.ndarray        # (H,W) float32 0/1
    destructible: np.ndarray        # (H,W) float32 0/1
    break_cost: np.ndarray          # (H,W) float32 原始代价（未归一）
    dynamic: np.ndarray             # (H,W) float32 动态实体
    portals: Dict[Cell, Dict[str, Any]] = field(default_factory=dict)

    def in_bounds(self, x: int, y: int) -> bool:
        return 0 <= x < self.width and 0 <= y < self.height

    def walkable(self, x: int, y: int) -> bool:
        if not self.in_bounds(x, y):
            return False
        return bool(self.passable[y, x]) and not bool(self.touch_warp[y, x])

    def breakable(self, x: int, y: int) -> bool:
        return self.in_bounds(x, y) and float(self.destructible[y, x]) > 0.0

    def cost(self, x: int, y: int, allow_destroy: bool, max_break_cost: float) -> Optional[float]:
        if self.walkable(x, y):
            return 1.0
        if allow_destroy and self.breakable(x, y):
            bc = float(self.break_cost[y, x])
            if bc <= max_break_cost:
                return 1.0 + bc
        return None

    # ---------- 11 通道 ----------
    def build_11ch(self, intended_portals: Iterable[Cell] = (), hazard_portals: Iterable[Cell] = (),
                   visit_heatmap: Optional[np.ndarray] = None) -> np.ndarray:
        ch = np.zeros((11, self.height, self.width), dtype=np.float32)
        ch[0] = np.where(self.walkable_all(), 1.0, 0.0)
        ch[1] = np.where(self.walkable_all(), 0.0, 1.0)
        ch[2] = self.interactable
        ch[3] = np.clip(self.break_cost / 5.0, 0.0, 1.0)
        ch[6] = self.dynamic
        for (x, y) in intended_portals:
            if self.in_bounds(x, y):
                ch[8, y, x] = 1.0
        for (x, y) in hazard_portals:
            if self.in_bounds(x, y) and ch[8, y, x] == 0.0:
                ch[9, y, x] = 1.0
        if visit_heatmap is not None and visit_heatmap.shape == (self.height, self.width):
            ch[10] = np.clip(visit_heatmap, 0.0, 1.0)
        return ch

    def walkable_all(self) -> np.ndarray:
        return self.passable & ~self.touch_warp

    def window(self, full: np.ndarray, x: int, y: int, size: int = 21, channels: int = 11) -> np.ndarray:
        half = size // 2
        out = np.zeros((channels, size, size), dtype=np.float32)
        x0, y0 = x - half, y - half
        sx0, sy0 = max(0, x0), max(0, y0)
        sx1, sy1 = min(self.width, x0 + size), min(self.height, y0 + size)
        if sx1 > sx0 and sy1 > sy0:
            out[:, sy0 - y0:sy1 - y0, sx0 - x0:sx1 - x0] = full[:, sy0:sy1, sx0:sx1]
        return out

    def astar(self, start: Cell, goals: Iterable[Cell] | Cell, allow_destroy: bool = False,
              max_break_cost: float = 0.0, forbid: Iterable[Cell] = (),
              max_nodes: int = 120000) -> Optional[List[Cell]]:
        if isinstance(goals, tuple) and len(goals) == 2 and isinstance(goals[0], (int, float)):
            goal_list: Sequence[Sequence[int]] = [goals]
        else:
            goal_list = list(goals)  # type: ignore[arg-type]
        goal_set: Set[Cell] = {(int(g[0]), int(g[1])) for g in goal_list}
        if not goal_set:
            return None
        forbid_set = set(forbid)
        sx, sy = int(start[0]), int(start[1])
        if (sx, sy) in goal_set:
            return [(sx, sy)]

        def h(x: int, y: int) -> int:
            return min(abs(x - gx) + abs(y - gy) for gx, gy in goal_set)

        open_heap: List[Tuple[float, int, int]] = [(float(h(sx, sy)), sx, sy)]
        g_score: Dict[Cell, float] = {(sx, sy): 0.0}
        came: Dict[Cell, Cell] = {}
        closed: Set[Cell] = set()
        expanded = 0
        while open_heap:
            _, x, y = heapq.heappop(open_heap)
            if (x, y) in closed:
                continue
            closed.add((x, y))
            expanded += 1
            if expanded > max_nodes:
                return None
            if (x, y) in goal_set:
                path = [(x, y)]
                cur = (x, y)
                while cur in came:
                    cur = came[cur]
                    path.append(cur)
                path.reverse()
                return path
            for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                nx, ny = x + dx, y + dy
                if not self.in_bounds(nx, ny) or (nx, ny) in forbid_set:
                    continue
                step = self.cost(nx, ny, allow_destroy, max_break_cost)
                if step is None:
                    continue
                ng = g_score[(x, y)] + step
                if ng < g_score.get((nx, ny), float("inf")):
                    g_score[(nx, ny)] = ng
                    came[(nx, ny)] = (x, y)
                    heapq.heappush(open_heap, (ng + h(nx, ny), nx, ny))
        return None

    def nearest_walkable(self, target: Cell, radius: int = 3) -> Optional[Cell]:
        tx, ty = int(target[0]), int(target[1])
        if self.walkable(tx, ty):
            return (tx, ty)
        best: Optional[Cell] = None
        best_d = 1e9
        for r in range(1, radius + 1):
            for dx in range(-r, r + 1):
                for dy in range(-r, r + 1):
                    if max(abs(dx), abs(dy)) != r:
                        continue
                    x, y = tx + dx, ty + dy
                    if self.walkable(x, y):
                        d = abs(dx) + abs(dy)
                        if d < best_d:
                            best_d = d
                            best = (x, y)
            if best:
                return best
        return None


def _set(arr: np.ndarray, x: int, y: int, value: float) -> None:
    h, w = arr.shape
    if 0 <= x < w and 0 <= y < h:
        arr[y, x] = value


def build_grid(payload: Dict[str, Any], name: Optional[str] = None) -> Optional[MapGrid]:
    loc = payload.get("location") if isinstance(payload, dict) and "location" in payload else payload
    if not isinstance(loc, dict):
        return None
    width = int(loc.get("width") or 0)
    height = int(loc.get("height") or 0)
    passability = loc.get("passability") or []
    if width <= 0 or height <= 0 or len(passability) < height:
        return None

    passable = np.zeros((height, width), dtype=bool)
    touch_warp = np.zeros((height, width), dtype=bool)
    closed_door = np.zeros((height, width), dtype=bool)
    for y in range(min(height, len(passability))):
        row = passability[y] or []
        for x in range(min(width, len(row))):
            info = row[x] or {}
            passable[y, x] = bool(info.get("passable"))
            touch_warp[y, x] = bool(info.get("touch_warp"))
            closed_door[y, x] = bool(info.get("closed_door"))

    interactable = np.zeros((height, width), dtype=np.float32)
    destructible = np.zeros((height, width), dtype=np.float32)
    break_cost = np.zeros((height, width), dtype=np.float32)
    dynamic = np.zeros((height, width), dtype=np.float32)

    def add(x: int, y: int, cost: Optional[float], dyn: bool = False) -> None:
        if not (0 <= x < width and 0 <= y < height):
            return
        interactable[y, x] = 1.0
        if cost is not None:
            destructible[y, x] = 1.0
            break_cost[y, x] = max(break_cost[y, x], float(cost))
        if dyn:
            dynamic[y, x] = 1.0

    for obj in loc.get("objects") or []:
        nm = _norm(str(obj.get("name") or ""))
        cost = BREAK_COST.get(nm)
        add(int(obj.get("x") or 0), int(obj.get("y") or 0), cost)

    for tf in loc.get("terrain_features") or []:
        kind = str(tf.get("type") or "")
        nm = _norm(kind)
        x, y = int(tf.get("x") or 0), int(tf.get("y") or 0)
        if kind == "Tree":
            growth = int(tf.get("growth") or 0)
            add(x, y, 3.0 if growth > 2 and not tf.get("stump") else 2.0)
        elif kind == "HoeDirt":
            add(x, y, None)
        elif nm in ("grass", "bush"):
            add(x, y, 1.0)

    for rc in loc.get("resource_clumps") or []:
        add(int(rc.get("x") or 0), int(rc.get("y") or 0), 4.0)

    for b in loc.get("buildings") or []:
        add(int(b.get("x") or 0), int(b.get("y") or 0), None)

    for f in loc.get("furniture") or []:
        add(int(f.get("x") or 0), int(f.get("y") or 0), None)

    for tp in loc.get("tile_properties") or []:
        props = tp.get("props") or {}
        if props.get("Action") or props.get("TouchAction"):
            add(int(tp.get("x") or 0), int(tp.get("y") or 0), None)

    for ch in list(loc.get("characters") or []) + list(loc.get("animals") or []):
        add(int(ch.get("x") or 0), int(ch.get("y") or 0), None, dyn=True)

    portals: Dict[Cell, Dict[str, Any]] = {}
    for row_i, row in enumerate(passability):
        for x, cell in enumerate(row or []):
            if isinstance(cell, dict) and cell.get("touch_warp"):
                portals[(x, row_i)] = {"kind": "warp_tile", "to": "", "to_x": -1, "to_y": -1}
    for w in loc.get("warps") or []:
        key = (int(w.get("x") or 0), int(w.get("y") or 0))
        meta = portals.setdefault(key, {"kind": "warp", "to": "", "to_x": -1, "to_y": -1})
        meta["to"] = str(w.get("target") or "")
        meta["to_x"] = int(w.get("target_x") or -1)
        meta["to_y"] = int(w.get("target_y") or -1)
    for b in loc.get("buildings") or []:
        ix, iy = int(b.get("door_x") or -1), int(b.get("door_y") or -1)
        if ix >= 0 and iy >= 0 and b.get("indoors"):
            portals[(ix, iy)] = {"kind": "building_door", "to": str(b.get("indoors")), "to_x": -1, "to_y": -1}

    return MapGrid(
        name=str(name or loc.get("name") or ""),
        width=width, height=height,
        passable=passable, touch_warp=touch_warp, closed_door=closed_door,
        interactable=interactable, destructible=destructible, break_cost=break_cost,
        dynamic=dynamic, portals=portals,
    )


def gate_window(obs: np.ndarray, grid: MapGrid, size: int = 21) -> np.ndarray:
    """把 (C,size,size) 窗口里的水印/越界清掉，保证玩家格恒在中心（训练/推理一致）。"""
    out = obs.copy()
    half = size // 2
    if out.shape[1] == size and out.shape[2] == size:
        out[4, half, half] = 1.0
    return out
