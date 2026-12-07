# -*- coding: utf-8 -*-
"""MoveDecision v3 真实地图 2D 环境。

设计目标（与 v2 的 8 通道 / 玩具地图彻底分离）：
  * 观测：  (11, 21, 21) 自我中心窗口 + (8,) policy flags
  * 动作：  0=上 1=右 2=下 3=左 4=BREAK_OBSTACLE 5=INTERACT 6=WAIT
  * 地图：  只使用 datasets/real_world 下真实 WorldDump 的 GameLocation
  * 7 场景：static_path / dynamic_obstacle / entity_tracking / authorized_break /
            map_recovery / portal_approach_and_enter / portal_avoidance_transit

11 通道：
  0 可通行          1 不可破坏阻挡       2 可交互物体
  3 可破坏障碍(cost/5) 4 玩家             5 最终目标
  6 动态实体        7 局部前瞻路标        8 目标连接点(Warp/梯子)
  9 非目标连接点危险区 10 近期访问足迹衰减热图

注意：所有坐标均为游戏习惯的 (x, y)，数组索引为 [y, x]。
"""
from __future__ import annotations

import heapq
import json
import math
import random
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np

ACTIONS: Tuple[str, ...] = (
    "UP",
    "RIGHT",
    "DOWN",
    "LEFT",
    "BREAK_OBSTACLE",
    "INTERACT",
    "WAIT",
)
# 动作顺序必须与训练 / 推理侧完全一致：上、右、下、左
DIRS: Tuple[Tuple[int, int], ...] = ((0, -1), (1, 0), (0, 1), (-1, 0))
DIR_ACTION: Dict[Tuple[int, int], int] = {d: i for i, d in enumerate(DIRS)}
SCENARIOS_V3: Tuple[str, ...] = (
    "static_path",
    "dynamic_obstacle",
    "entity_tracking",
    "authorized_break",
    "map_recovery",
    "portal_approach_and_enter",
    "portal_avoidance_transit",
)

MINE_LADDER_TILES = {173: "ladder", 115: "shaft", 112: "elevator"}
NEIGHBORS_4: Tuple[Tuple[int, int], ...] = DIRS


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _clip01(v: float) -> float:
    return float(min(1.0, max(0.0, v)))


def _manhattan(a: Tuple[int, int], b: Tuple[int, int]) -> int:
    return abs(int(a[0]) - int(b[0])) + abs(int(a[1]) - int(b[1]))


def _iter_cells(h: int, w: int) -> Iterable[Tuple[int, int]]:
    for y in range(h):
        for x in range(w):
            yield x, y


def _as_set(v: Optional[Iterable[Tuple[int, int]]]) -> Set[Tuple[int, int]]:
    return {(int(x), int(y)) for x, y in (v or ())}


def bfs_distances(
    map_obj: "RealMapV3",
    start: Tuple[int, int],
    *,
    hazard_portals: Optional[Set[Tuple[int, int]]] = None,
    dynamic_blocked: Optional[Set[Tuple[int, int]]] = None,
    max_distance: int = 100000,
) -> Dict[Tuple[int, int], int]:
    """真实碰撞网格上的四方向 BFS，返回从 start 出发的步数。"""
    h, w = map_obj.height, map_obj.width
    start = (int(start[0]), int(start[1]))
    if not (0 <= start[0] < w and 0 <= start[1] < h):
        return {}
    hazard = hazard_portals or set()
    dyn = dynamic_blocked or set()
    dist: Dict[Tuple[int, int], int] = {start: 0}
    q: Deque[Tuple[int, int]] = deque([start])
    while q:
        x, y = q.popleft()
        d = dist[(x, y)]
        if d >= max_distance:
            continue
        for dx, dy in DIRS:
            nx, ny = x + dx, y + dy
            if not (0 <= nx < w and 0 <= ny < h):
                continue
            if (nx, ny) in dist or (nx, ny) in hazard or (nx, ny) in dyn:
                continue
            if not bool(map_obj.passable[ny, nx]):
                continue
            dist[(nx, ny)] = d + 1
            q.append((nx, ny))
    return dist


# ---------------------------------------------------------------------------
# 地图加载
# ---------------------------------------------------------------------------


def _is_destructible_name(name: str, kind: str) -> bool:
    n = (name or "").lower()
    k = (kind or "").lower()
    if k in ("litter", "grass", "bush", "tree", "resourceclump", "resource_clump"):
        return True
    return any(t in n for t in ("stone", "weed", "twig", "branch", "boulder", "rock", "stump"))


def _break_cost_for_object(name: str, kind: str, raw: Dict[str, Any]) -> int:
    n = (name or "").lower()
    k = (kind or "").lower()
    if k == "resourceclump" or k == "resource_clump":
        return 3
    if k == "tree":
        growth = int(raw.get("growth") or 3)
        return 1 if growth <= 2 or raw.get("stump") else 3
    if any(t in n for t in ("boulder", "rock", "stump")):
        return 3
    if any(t in n for t in ("stone", "weed", "twig", "branch", "grass")):
        return 1
    return 2


@dataclass
class RealMapV3:
    """一张真实 GameLocation 的可训练数组表示。"""

    name: str
    width: int
    height: int
    passable: np.ndarray        # (H,W) bool
    blocked: np.ndarray         # (H,W) bool  不可破坏/永久阻挡
    interactable: np.ndarray    # (H,W) bool
    destructible: np.ndarray    # (H,W) bool
    break_cost: np.ndarray      # (H,W) float32，真实 1..5 体力代价
    dynamic: np.ndarray         # (H,W) bool，快照 / 运行时动态实体
    portals: Set[Tuple[int, int]] = field(default_factory=set)
    portal_targets: Dict[Tuple[int, int], str] = field(default_factory=dict)
    portal_kinds: Dict[Tuple[int, int], str] = field(default_factory=dict)
    closed_door: np.ndarray = field(default_factory=lambda: np.zeros((0, 0), dtype=bool))
    warps: List[Dict[str, Any]] = field(default_factory=list)
    source_path: str = ""
    static_channels: np.ndarray = field(default_factory=lambda: np.zeros((11, 0, 0), dtype=np.float32))

    # 运行时附加字段（不是静态地图的一部分）
    player_pos: Optional[Tuple[int, int]] = None
    goal: Optional[Tuple[int, int]] = None
    waypoint: Optional[Tuple[int, int]] = None

    def __post_init__(self) -> None:
        if self.closed_door.shape != (self.height, self.width):
            self.closed_door = np.zeros((self.height, self.width), dtype=bool)
        self.rebuild_static()

    def rebuild_static(self) -> None:
        """重建 11 通道中只依赖地图的 0/1/2/3/6 通道。"""
        ch = np.zeros((11, self.height, self.width), dtype=np.float32)
        ch[0] = self.passable.astype(np.float32)
        ch[1] = self.blocked.astype(np.float32)
        ch[2] = self.interactable.astype(np.float32)
        ch[3] = np.clip(self.break_cost.astype(np.float32) / 5.0, 0.0, 1.0)
        ch[6] = self.dynamic.astype(np.float32)
        self.static_channels = ch

    def clone(self) -> "RealMapV3":
        return RealMapV3(
            name=self.name,
            width=self.width,
            height=self.height,
            passable=self.passable.copy(),
            blocked=self.blocked.copy(),
            interactable=self.interactable.copy(),
            destructible=self.destructible.copy(),
            break_cost=self.break_cost.copy(),
            dynamic=self.dynamic.copy(),
            portals=set(self.portals),
            portal_targets=dict(self.portal_targets),
            portal_kinds=dict(self.portal_kinds),
            closed_door=self.closed_door.copy(),
            warps=[dict(w) for w in self.warps],
            source_path=self.source_path,
            static_channels=self.static_channels.copy(),
            player_pos=self.player_pos,
            goal=self.goal,
            waypoint=self.waypoint,
        )

    def in_bounds(self, x: int, y: int) -> bool:
        return 0 <= x < self.width and 0 <= y < self.height

    @property
    def area(self) -> int:
        return max(1, self.width * self.height)

    def breakable_neighbors(self, pos: Tuple[int, int], max_cost: int) -> List[Tuple[int, int, float]]:
        out: List[Tuple[int, int, float]] = []
        x, y = int(pos[0]), int(pos[1])
        for dx, dy in DIRS:
            nx, ny = x + dx, y + dy
            if not self.in_bounds(nx, ny):
                continue
            if self.destructible[ny, nx] and not self.passable[ny, nx]:
                c = float(self.break_cost[ny, nx])
                if c <= float(max_cost) + 1e-9:
                    out.append((nx, ny, c))
        return out


def _location_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    if isinstance(payload, dict) and isinstance(payload.get("location"), dict):
        return payload["location"]
    return payload


def load_real_map(payload: Dict[str, Any], name: Optional[str] = None) -> RealMapV3:
    """从真实 WorldDump JSON 构建 RealMapV3。

    `payload` 可以是整个 `{"ok": true, "location": {...}}`，也可以直接是 location dict。
    """
    loc = _location_payload(payload)
    passability = loc.get("passability") or []
    width = int(loc.get("width") or 0)
    height = int(loc.get("height") or 0)
    if height <= 0 and passability:
        height = len(passability)
    if width <= 0 and passability:
        width = max((len(row) for row in passability if isinstance(row, list)), default=0)
    if width <= 0 or height <= 0:
        raise ValueError(f"非法地图尺寸: {loc.get('name')} {width}x{height}")

    passable = np.zeros((height, width), dtype=bool)
    touch_warp = np.zeros((height, width), dtype=bool)
    closed_door = np.zeros((height, width), dtype=bool)
    for y in range(height):
        row = passability[y] if y < len(passability) else []
        for x in range(width):
            info = row[x] if x < len(row) and isinstance(row[x], dict) else {}
            p = bool(info.get("passable"))
            d = bool(info.get("closed_door"))
            tw = bool(info.get("touch_warp"))
            # 室内关着的门由 Mod 的 move_to 打开，本环境视为可通行 + 可交互。
            if d and not tw:
                p = True
            passable[y, x] = p
            touch_warp[y, x] = tw
            closed_door[y, x] = d

    portal_cells: Set[Tuple[int, int]] = set()
    portal_targets: Dict[Tuple[int, int], str] = {}
    portal_kinds: Dict[Tuple[int, int], str] = {}

    def add_portal(x: int, y: int, kind: str, target: str = "") -> None:
        if not (0 <= x < width and 0 <= y < height):
            return
        portal_cells.add((x, y))
        portal_kinds.setdefault((x, y), kind)
        if target:
            portal_targets.setdefault((x, y), target)

    # 1) 真实感知的 touch_warp 格
    ys, xs = np.where(touch_warp)
    for x, y in zip(xs.tolist(), ys.tolist()):
        add_portal(int(x), int(y), "touch_warp")
        touch_warp[y, x] = True

    # 2) GameLocation.warps 中落在真实地图内、可站立的连接点。
    #    WorldDump 的 passability.touch_warp 只覆盖 TouchAction Warp，普通
    #    GameLocation.warps 常为 touch_warp=false；这里把真实 warp 也纳入连接点，
    #    否则 portal_* 场景在 87 张真实地图上几乎无样本。
    warps: List[Dict[str, Any]] = []
    for raw in loc.get("warps") or []:
        try:
            x, y = int(raw.get("x")), int(raw.get("y"))
        except (TypeError, ValueError):
            continue
        if not (0 <= x < width and 0 <= y < height):
            continue
        if not bool(passable[y, x]):
            continue
        target = str(raw.get("target") or "")
        warps.append(dict(raw))
        add_portal(x, y, "warp", target)

    # 3) 矿洞的真实特殊 tile（只对 mines 生效，防止普通地图的同 index 装饰被误判）
    stem = Path(str(loc.get("source_path") or "")).stem.lower()
    is_mine = "mine" in str(loc.get("name") or "").lower() or "level_" in stem or bool(loc.get("_is_mine"))
    if is_mine:
        map_data = loc.get("map") or {}
        for layer in map_data.get("layers") or []:
            tiles = layer.get("tile_index")
            if tiles is None:
                tiles = layer.get("tiles")
            if not isinstance(tiles, list):
                continue
            layer_w = int(layer.get("width") or width)
            layer_h = int(layer.get("height") or height)
            if tiles and not isinstance(tiles[0], (list, tuple)):
                # 兼容 "tiles": 展平后的 [h*w] 格式
                if len(tiles) == layer_w * layer_h:
                    tiles = [tiles[y * layer_w : (y + 1) * layer_w] for y in range(layer_h)]
            for y, row in enumerate(tiles):
                if not isinstance(row, list):
                    continue
                for x, tile in enumerate(row):
                    try:
                        tile_i = int(tile)
                    except (TypeError, ValueError):
                        continue
                    kind = MINE_LADDER_TILES.get(tile_i)
                    if kind:
                        add_portal(x, y, f"mine_{kind}")
                        # 梯子/竖井/电梯本身通常不是可站立格；v3 的任务定义是
                        # “走到连接点即完成”，因此对目标连接点显式开一个可进入洞。
                        passable[y, x] = True

    # 目标连接点允许进入；否则 portal_approach 无法“走到即完成”。
    for x, y in portal_cells:
        passable[y, x] = True

    interactable = np.zeros((height, width), dtype=bool)
    destructible = np.zeros((height, width), dtype=bool)
    break_cost = np.zeros((height, width), dtype=np.float32)
    dynamic = np.zeros((height, width), dtype=bool)

    def mark_interactable(x: int, y: int) -> None:
        if 0 <= x < width and 0 <= y < height:
            interactable[y, x] = True

    def mark_destructible(x: int, y: int, cost: int) -> None:
        if 0 <= x < width and 0 <= y < height:
            destructible[y, x] = True
            break_cost[y, x] = max(break_cost[y, x], float(max(1, min(5, int(cost)))))

    for obj in loc.get("objects") or []:
        try:
            x, y = int(obj.get("x")), int(obj.get("y"))
        except (TypeError, ValueError):
            continue
        if not (0 <= x < width and 0 <= y < height):
            continue
        name_o = str(obj.get("name") or "")
        kind_o = str(obj.get("type") or "Object")
        mark_interactable(x, y)
        if _is_destructible_name(name_o, kind_o) or kind_o.lower() == "litter":
            mark_destructible(x, y, _break_cost_for_object(name_o, kind_o, obj))

    for tf in loc.get("terrain_features") or []:
        try:
            x, y = int(tf.get("x")), int(tf.get("y"))
        except (TypeError, ValueError):
            continue
        if not (0 <= x < width and 0 <= y < height):
            continue
        kind_t = str(tf.get("type") or "")
        if kind_t in ("Tree", "Grass", "Bush"):
            mark_destructible(x, y, _break_cost_for_object(kind_t, kind_t, tf))
            if kind_t == "Grass":
                mark_interactable(x, y)

    for rc in loc.get("resource_clumps") or []:
        try:
            x, y = int(rc.get("x")), int(rc.get("y"))
        except (TypeError, ValueError):
            continue
        if 0 <= x < width and 0 <= y < height:
            mark_destructible(x, y, 3)
            mark_interactable(x, y)

    # 大型地形（真实 Bush/Tree 常以 left/top/right/bottom 矩形导出）
    for lf in loc.get("large_terrain_features") or []:
        kind_l = str(lf.get("type") or "")
        if kind_l not in ("Bush", "Tree"):
            continue
        cost = 1 if kind_l == "Bush" else 3
        try:
            left = int(lf.get("left", lf.get("x", 0)))
            top = int(lf.get("top", lf.get("y", 0)))
            right = int(lf.get("right", left))
            bottom = int(lf.get("bottom", top))
        except (TypeError, ValueError):
            continue
        for yy in range(max(0, top), min(height, bottom + 1)):
            for xx in range(max(0, left), min(width, right + 1)):
                mark_destructible(xx, yy, cost)
                mark_interactable(xx, yy)

    for b in loc.get("buildings") or []:
        try:
            x, y = int(b.get("x")), int(b.get("y"))
        except (TypeError, ValueError):
            continue
        mark_interactable(x, y)

    for f in loc.get("furniture") or []:
        try:
            x, y = int(f.get("x")), int(f.get("y"))
        except (TypeError, ValueError):
            continue
        mark_interactable(x, y)

    for tp in loc.get("tile_properties") or []:
        try:
            x, y = int(tp.get("x")), int(tp.get("y"))
        except (TypeError, ValueError):
            continue
        props = tp.get("props") or {}
        if isinstance(props, dict) and (props.get("Action") or props.get("TouchAction")):
            mark_interactable(x, y)

    for npc in list(loc.get("characters") or []) + list(loc.get("animals") or []):
        try:
            x, y = int(npc.get("x")), int(npc.get("y"))
        except (TypeError, ValueError):
            continue
        if 0 <= x < width and 0 <= y < height:
            dynamic[y, x] = True
            mark_interactable(x, y)

    for x, y in portal_cells:
        mark_interactable(x, y)

    # 关着的门在 Mod move_to 语义下是“可交互后可通行”的格
    door_ys, door_xs = np.where(closed_door)
    for x, y in zip(door_xs.tolist(), door_ys.tolist()):
        mark_interactable(int(x), int(y))

    # 永久阻挡：不可站立且不可破坏。可破坏的树/石/杂草走 Ch3，
    # 不重复进 Ch1，网络才能区分“硬墙”和“可破障碍”。
    blocked = (~passable) & (~destructible)

    return RealMapV3(
        name=str(name or loc.get("name") or ""),
        width=width,
        height=height,
        passable=passable,
        blocked=blocked,
        interactable=interactable,
        destructible=destructible,
        break_cost=break_cost,
        dynamic=dynamic,
        portals=portal_cells,
        portal_targets=portal_targets,
        portal_kinds=portal_kinds,
        closed_door=closed_door,
        warps=warps,
        source_path=str(loc.get("source_path") or ""),
    )


class RealMapV3Pool:
    """真实地图池：maps/*.json + mines/level_*.json。"""

    def __init__(self, data_dir: Optional[str | Path] = None, min_passable: int = 8, seed: int = 2026) -> None:
        self.data_dir = Path(data_dir) if data_dir else (Path(__file__).resolve().parents[3] / "datasets" / "real_world")
        self.rng = random.Random(seed)
        self.maps: List[RealMapV3] = []
        self._by_name: Dict[str, RealMapV3] = {}
        self._by_stem: Dict[str, RealMapV3] = {}
        self.load_errors = 0

        paths: List[Path] = []
        maps_dir = self.data_dir / "maps"
        mines_dir = self.data_dir / "mines"
        if maps_dir.is_dir():
            paths.extend(sorted(maps_dir.glob("*.json")))
        if mines_dir.is_dir():
            paths.extend(sorted(mines_dir.glob("level_*.json")))
        if not paths:
            raise RuntimeError(f"没有找到真实地图 JSON: {self.data_dir}")

        for path in paths:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(payload, dict) and isinstance(payload.get("location"), dict):
                    payload["location"]["source_path"] = str(path)
                mp = load_real_map(payload, name=None)
                if int(mp.passable.sum()) < min_passable:
                    continue
                self.maps.append(mp)
                self._by_name[mp.name] = mp
                self._by_name[mp.name.lower()] = mp
                self._by_stem[path.stem] = mp
                self._by_stem[path.stem.lower()] = mp
            except Exception:  # noqa: BLE001 - 单张坏图不影响整个地图池
                self.load_errors += 1
                continue

        if not self.maps:
            raise RuntimeError(f"没有可用真实地图: {self.data_dir}")

    @property
    def map_count(self) -> int:
        return len(self.maps)

    def by_name(self, name: str) -> Optional[RealMapV3]:
        key = str(name or "")
        return self._by_name.get(key) or self._by_name.get(key.lower()) or self._by_stem.get(key) or self._by_stem.get(key.lower())

    def sample(self, rng: Optional[random.Random] = None) -> RealMapV3:
        return (rng or self.rng).choice(self.maps)

    def with_portals(self) -> List[RealMapV3]:
        return [m for m in self.maps if m.portals]

    def playable(self, minimum_passable: int = 25) -> List[RealMapV3]:
        out = [m for m in self.maps if int(m.passable.sum()) >= minimum_passable]
        return out or list(self.maps)

    def many_portals(self, minimum: int = 3) -> List[RealMapV3]:
        out = [m for m in self.maps if len(m.portals) >= minimum]
        if out:
            # portal_avoidance 要“路上大量真实 Warp”：优先连接点最多的真实地图，
            # 而不是在 3 个 portal 的小房间里草草经过。
            out.sort(key=lambda m: len(m.portals), reverse=True)
            keep = max(4, len(out) // 3)
            return out[:keep]
        return self.with_portals() or list(self.maps)


# ---------------------------------------------------------------------------
# 11 通道构建 / 窗口 / flags / 动作掩码
# ---------------------------------------------------------------------------


def build_11ch_map(
    map_obj: RealMapV3,
    intended_portals: Optional[Set[Tuple[int, int]]] = None,
    visit_heatmap: Optional[np.ndarray] = None,
) -> np.ndarray:
    """构建整图 (11,H,W) 通道。

    玩家 / 目标 / 路标从 `map_obj.player_pos / goal / waypoint` 读取；没有则为 0。
    Ch8 只标 intended_portals，Ch9 标其它所有真实连接点。
    """
    intended = _as_set(intended_portals)
    h, w = map_obj.height, map_obj.width
    if map_obj.static_channels.shape != (11, h, w):
        map_obj.rebuild_static()
    out = map_obj.static_channels.copy()
    out[6] = map_obj.dynamic.astype(np.float32, copy=False)

    px, py = (map_obj.player_pos if map_obj.player_pos is not None else (-9999, -9999))
    if map_obj.in_bounds(int(px), int(py)):
        out[4, int(py), int(px)] = 1.0

    gx, gy = (map_obj.goal if map_obj.goal is not None else (-9999, -9999))
    if map_obj.in_bounds(int(gx), int(gy)):
        out[5, int(gy), int(gx)] = 1.0

    wx, wy = (map_obj.waypoint if map_obj.waypoint is not None else (-9999, -9999))
    if map_obj.in_bounds(int(wx), int(wy)):
        out[7, int(wy), int(wx)] = 1.0

    for x, y in intended:
        if map_obj.in_bounds(x, y):
            out[8, y, x] = 1.0
    for x, y in map_obj.portals:
        if (x, y) not in intended and map_obj.in_bounds(x, y):
            out[9, y, x] = 1.0

    if visit_heatmap is not None and np.asarray(visit_heatmap).shape == (h, w):
        # 保留真实衰减计数，不在这里归一化；训练侧可自行做 robust scaling。
        out[10] = np.asarray(visit_heatmap, dtype=np.float32)
    return out


def project_lookahead_waypoint(
    path: Optional[Sequence[Tuple[int, int]]],
    cur: Tuple[int, int],
    radius: int = 6,
) -> Tuple[int, int]:
    """沿 A* 路径投射 5–7 格局部前瞻路标（到终点不足则取终点）。"""
    if not path:
        return (int(cur[0]), int(cur[1]))
    pts = [(int(x), int(y)) for x, y in path]
    if not pts:
        return (int(cur[0]), int(cur[1]))
    radius = max(1, int(radius))
    pts = [(int(x), int(y)) for x, y in path]
    if not pts:
        return (int(cur[0]), int(cur[1]))
    cur_i = (int(cur[0]), int(cur[1]))
    if cur_i in pts:
        idx = pts.index(cur_i)
        return pts[min(len(pts) - 1, idx + radius)]
    # 路径若不含当前格（有些调用方只传未来点），按路径步数取第 radius 个未来点。
    if _manhattan(pts[0], cur_i) <= 1:
        return pts[min(len(pts) - 1, max(0, radius - 1))]
    chosen = pts[-1]
    for pt in pts:
        if _manhattan(pt, cur_i) >= radius:
            chosen = pt
            break
        chosen = pt
    return chosen


def extract_ego_11ch_window(
    full_11ch: np.ndarray,
    x: int,
    y: int,
    size: int = 21,
) -> np.ndarray:
    """从整图切出 (11,size,size) 自我中心窗口；越界补 0，玩家在正中心。"""
    full = np.asarray(full_11ch, dtype=np.float32)
    if full.ndim != 3 or full.shape[0] != 11:
        raise ValueError(f"full_11ch 必须是 (11,H,W)，实际 {full.shape}")
    size = int(size)
    if size % 2 == 0:
        size += 1
    half = size // 2
    _, h, w = full.shape
    out = np.zeros((11, size, size), dtype=np.float32)
    x, y = int(x), int(y)
    x0, x1 = max(0, x - half), min(w, x + half + 1)
    y0, y1 = max(0, y - half), min(h, y + half + 1)
    if x0 < x1 and y0 < y1:
        ox0 = x0 - (x - half)
        oy0 = y0 - (y - half)
        out[:, oy0 : oy0 + (y1 - y0), ox0 : ox0 + (x1 - x0)] = full[:, y0:y1, x0:x1]
    return out


def compute_action_mask_v3(
    map_obj: RealMapV3,
    x: int,
    y: int,
    allow_destroy: bool,
    max_break_cost: int,
    hazard_portals: Optional[Set[Tuple[int, int]]],
) -> np.ndarray:
    """7 维硬动作掩码；hazard portal / 硬墙 / 动态实体 / 超预算破障均为 0。"""
    hazard = _as_set(hazard_portals)
    mask = np.zeros(7, dtype=np.float32)
    h, w = map_obj.height, map_obj.width
    x, y = int(x), int(y)
    if not (0 <= x < w and 0 <= y < h):
        mask[6] = 1.0
        return mask
    dyn = map_obj.dynamic
    for idx, (dx, dy) in enumerate(DIRS):
        nx, ny = x + dx, y + dy
        if not (0 <= nx < w and 0 <= ny < h):
            continue
        if (nx, ny) in hazard:
            continue
        if dyn[ny, nx] and map_obj.goal != (nx, ny):
            continue
        if bool(map_obj.passable[ny, nx]):
            mask[idx] = 1.0
    if allow_destroy and map_obj.breakable_neighbors((x, y), int(max_break_cost)):
        mask[4] = 1.0
    # INTERACT：站在/贴着最终目标，或站在连接点上
    if map_obj.goal is not None:
        gx, gy = map_obj.goal
        if _manhattan((x, y), (gx, gy)) <= 1:
            mask[5] = 1.0
    if (x, y) in map_obj.portals:
        mask[5] = 1.0
    mask[6] = 1.0
    return mask


def build_policy_flags_v3(
    player_pos: Tuple[int, int],
    waypoint_pos: Tuple[int, int],
    goal_pos: Tuple[int, int],
    allow_destroy: bool,
    max_break_cost: int,
    is_tracking_entity: bool,
    is_entering_portal: bool,
) -> np.ndarray:
    """8 维 policy flags；后四维严格按规格除以 10 个网格尺度。"""
    wdx = float(waypoint_pos[0] - player_pos[0])
    wdy = float(waypoint_pos[1] - player_pos[1])
    gdx = float(goal_pos[0] - player_pos[0])
    gdy = float(goal_pos[1] - player_pos[1])
    return np.array(
        [
            1.0 if allow_destroy else 0.0,
            min(1.0, max(0.0, float(max_break_cost) / 5.0)),
            1.0 if is_tracking_entity else 0.0,
            1.0 if is_entering_portal else 0.0,
            wdx / 10.0,
            wdy / 10.0,
            gdx / 10.0,
            gdy / 10.0,
        ],
        dtype=np.float32,
    )


# ---------------------------------------------------------------------------
# A*
# ---------------------------------------------------------------------------


def astar_path(
    map_obj: RealMapV3,
    start: Tuple[int, int],
    goal: Tuple[int, int],
    *,
    allow_destroy: bool = False,
    max_break_cost: int = 0,
    hazard_portals: Optional[Set[Tuple[int, int]]] = None,
    dynamic_blocked: Optional[Set[Tuple[int, int]]] = None,
    weighted: bool = True,
    max_expansions: int = 300000,
) -> Optional[List[Tuple[int, int]]]:
    """真实碰撞网格四方向 A*。

    allow_destroy=True 时，`break_cost <= max_break_cost` 的可破坏格可通行，
    步代价为 `1 + break_cost`（weighted=False 时统一为 1，用于纯距离势能）。
    非目标 hazard portal 永远绕开；目标格即使在 hazard 中也允许。
    """
    h, w = map_obj.height, map_obj.width
    start = (int(start[0]), int(start[1]))
    goal = (int(goal[0]), int(goal[1]))
    if not (0 <= start[0] < w and 0 <= start[1] < h and 0 <= goal[0] < w and 0 <= goal[1] < h):
        return None
    if start == goal:
        return [start]
    hazard = hazard_portals or set()
    dyn = dynamic_blocked or set()
    max_break_cost = int(max_break_cost)

    def pass_cost(x: int, y: int) -> Optional[float]:
        if not (0 <= x < w and 0 <= y < h):
            return None
        if (x, y) == goal:
            return 1.0
        if (x, y) in hazard:
            return None
        if (x, y) in dyn:
            return None
        if bool(map_obj.passable[y, x]):
            return 1.0
        if allow_destroy and bool(map_obj.destructible[y, x]):
            c = float(map_obj.break_cost[y, x])
            if c <= float(max_break_cost) + 1e-9:
                return (1.0 + c) if weighted else 1.0
        return None

    open_heap: List[Tuple[float, float, int, int]] = []
    g0 = 0.0
    heapq.heappush(open_heap, (float(_manhattan(start, goal)), g0, start[0], start[1]))
    came_from: Dict[Tuple[int, int], Tuple[int, int]] = {}
    g_score: Dict[Tuple[int, int], float] = {start: 0.0}
    closed: Set[Tuple[int, int]] = set()
    expansions = 0

    while open_heap:
        _, g, x, y = heapq.heappop(open_heap)
        cur = (x, y)
        if cur in closed:
            continue
        if g > g_score.get(cur, float("inf")) + 1e-9:
            continue
        closed.add(cur)
        if cur == goal:
            path = [cur]
            while cur in came_from:
                cur = came_from[cur]
                path.append(cur)
            path.reverse()
            return path
        expansions += 1
        if expansions > max_expansions:
            return None
        for dx, dy in DIRS:
            nx, ny = x + dx, y + dy
            if not (0 <= nx < w and 0 <= ny < h) or (nx, ny) in closed:
                continue
            step_cost = pass_cost(nx, ny)
            if step_cost is None:
                continue
            ng = g + step_cost
            if ng + 1e-9 < g_score.get((nx, ny), float("inf")):
                g_score[(nx, ny)] = ng
                came_from[(nx, ny)] = cur
                heapq.heappush(open_heap, (ng + float(_manhattan((nx, ny), goal)), ng, nx, ny))
    return None


# ---------------------------------------------------------------------------
# 环境
# ---------------------------------------------------------------------------


@dataclass
class DynamicEntity:
    x: int
    y: int
    kind: str = "npc"
    is_target: bool = False

    @property
    def pos(self) -> Tuple[int, int]:
        return (int(self.x), int(self.y))


class _RetryScenario(Exception):
    pass


class RealMoveEnvV3:
    """真实地图 MoveDecision v3 环境（gym 风格 but 不依赖 gymnasium）。"""

    metadata = {"render_modes": ["ansi"]}

    def __init__(
        self,
        map_pool: Optional[RealMapV3Pool] = None,
        data_dir: Optional[str | Path] = None,
        scenario: str = "static_path",
        window_size: int = 21,
        max_steps: int = 260,
        seed: int = 2026,
        visibility_radius: int = 6,
        min_goal_distance: int = 7,
        max_goal_distance: int = 55,
    ) -> None:
        self.pool = map_pool or RealMapV3Pool(data_dir)
        self.scenario = scenario if scenario in SCENARIOS_V3 else "static_path"
        self.window_size = int(window_size)
        self.max_steps = int(max_steps)
        self.visibility_radius = int(visibility_radius)
        self.min_goal_distance = int(min_goal_distance)
        self.max_goal_distance = int(max_goal_distance)
        self.rng = random.Random(seed)
        self.seed_value = int(seed)

        self.map: Optional[RealMapV3] = None
        self.player_pos: List[int] = [0, 0]
        self.goal: Tuple[int, int] = (0, 0)
        self.start_pos: Tuple[int, int] = (0, 0)
        self.obs: np.ndarray = np.zeros((11, self.window_size, self.window_size), dtype=np.float32)
        self.flags: np.ndarray = np.zeros((8,), dtype=np.float32)
        self.full_11ch: np.ndarray = np.zeros((11, 0, 0), dtype=np.float32)
        self.visit_heatmap: np.ndarray = np.zeros((0, 0), dtype=np.float32)
        self.action_mask: np.ndarray = np.ones(7, dtype=np.float32)
        self.episode_meta: Dict[str, Any] = {}
        self.done: bool = True
        self.success: bool = False
        self.steps: int = 0
        self.allow_destroy: bool = False
        self.max_break_cost: int = 0
        self.intended_portals: Set[Tuple[int, int]] = set()
        self.hazard_portals: Set[Tuple[int, int]] = set()
        self.entities: List[DynamicEntity] = []
        self.tracking_entity: Optional[DynamicEntity] = None
        self.submode: str = "standard"
        self.max_steps_effective: int = self.max_steps
        self._expert_path: Optional[List[Tuple[int, int]]] = None
        self._distance: int = 100000
        self._prev_action: int = -1
        self._last_expert_action: Optional[int] = None
        self._last_critical: bool = False
        self._goal_moved: bool = False
        self._initial_path_len: int = 1
        self._initial_path: List[Tuple[int, int]] = []
        self._initial_manhattan: int = 1
        self._initial_portal_near_ratio: float = 0.0
        self._recovery_at: int = 10 ** 9
        self._recovered: bool = False
        self._break_spent: float = 0.0
        self._breaks: int = 0
        self._portal_missteps: int = 0
        self._dynamic_step_k: int = 3
        self._last_info: Dict[str, Any] = {}

    # ------------------------------------------------------------------
    # 对外属性
    # ------------------------------------------------------------------
    @property
    def map_name(self) -> str:
        return self.map.name if self.map is not None else ""

    @property
    def width(self) -> int:
        return self.map.width if self.map is not None else 0

    @property
    def height(self) -> int:
        return self.map.height if self.map is not None else 0

    @property
    def player_xy(self) -> Tuple[int, int]:
        return (int(self.player_pos[0]), int(self.player_pos[1]))

    @property
    def target_pos(self) -> List[int]:
        """兼容 v2 命名；v3 中 target 就是 goal（tracking 时每步更新）。"""
        return [int(self.goal[0]), int(self.goal[1])]

    @property
    def dynamic_positions(self) -> Set[Tuple[int, int]]:
        return {e.pos for e in self.entities}

    # ------------------------------------------------------------------
    # reset
    # ------------------------------------------------------------------
    def reset(
        self,
        scenario: Optional[str] = None,
        map_name: Optional[str] = None,
        seed: Optional[int] = None,
    ) -> Tuple[np.ndarray, Dict[str, Any]]:
        if scenario is not None:
            if scenario not in SCENARIOS_V3:
                raise ValueError(f"未知场景 {scenario!r}，可选 {SCENARIOS_V3}")
            self.scenario = scenario
        if seed is not None:
            self.seed_value = int(seed)
            self.rng = random.Random(self.seed_value)
            # 场景中的随机障碍 / 动态实体都走 random.Random；这里同步 numpy，
            # 便于未来接入 numpy 采样时仍可复现。
            np.random.seed(self.seed_value % (2 ** 32 - 1))

        last_error: Optional[Exception] = None
        for attempt in range(120):
            try:
                self._reset_once(map_name=map_name)
                return self.obs, dict(self.episode_meta)
            except _RetryScenario as exc:
                last_error = exc
                continue
        raise RuntimeError(f"real_env_v3 无法构造场景 {self.scenario} map={map_name!r}: {last_error}")

    def _pick_map(self, map_name: Optional[str]) -> RealMapV3:
        if map_name:
            mp = self.pool.by_name(map_name)
            if mp is None:
                raise ValueError(f"地图池里没有 {map_name!r}")
            return mp
        if self.scenario == "portal_approach_and_enter":
            choices = self.pool.with_portals()
            if not choices:
                raise RuntimeError("真实地图池没有任何 portal，无法构造 portal_approach")
            return self.rng.choice(choices)
        if self.scenario == "portal_avoidance_transit":
            choices = self.pool.many_portals(3)
            return self.rng.choice(choices)
        return self.rng.choice(self.pool.playable())

    def _reset_once(self, map_name: Optional[str]) -> None:
        base = self._pick_map(map_name)
        self.map = base.clone()
        self._snapshot_dynamic = self.map.dynamic.copy()  # 真实快照 NPC/动物/怪物
        self.map.player_pos = None
        self.map.goal = None
        self.map.waypoint = None
        self.map.dynamic = np.zeros((self.map.height, self.map.width), dtype=bool)
        self.map.rebuild_static()
        self.episode_meta = {}
        self.done = False
        self.success = False
        self.steps = 0
        self.allow_destroy = False
        self.max_break_cost = 0
        self.intended_portals = set()
        self.hazard_portals = set()
        self.visit_heatmap = np.zeros((self.map.height, self.map.width), dtype=np.float32)
        self.entities = []
        self.tracking_entity = None
        self.submode = "standard"
        self._prev_action = -1
        self._last_expert_action = None
        self._last_critical = False
        self._goal_moved = False
        self._recovery_at = 10 ** 9
        self._recovered = False
        self._break_spent = 0.0
        self._breaks = 0
        self._portal_missteps = 0
        self._expert_path = None
        self._distance = 100000
        self._last_info = {}

        self._select_scenario_start()
        self._assign_initial_dynamic_entities()
        self._setup_scenario()
        self._sync_dynamic()
        if self.scenario == "entity_tracking":
            self._setup_tracking_entity()

        if self.scenario == "authorized_break" and self.submode == "short_detour" and self._expert_path:
            # 保留构建阶段选出的“短绕路”路径，避免最终 allow_destroy A* 又穿回灌木。
            self._distance = max(0, len(self._expert_path) - 1)
        else:
            self._plan(force=True)
        if self._expert_path is None:
            raise _RetryScenario(f"A* 不可达 {self.start_pos}->{self.goal}")
        self._initial_path_len = max(1, len(self._expert_path) - 1)
        self._initial_path = list(self._expert_path)
        self._initial_manhattan = max(1, _manhattan(self.start_pos, self.goal))
        self._initial_portal_near_ratio = self._portal_near_ratio(self._expert_path)
        if self.tracking_entity is not None:
            self.max_steps_effective = min(self.max_steps, max(90, int(self._initial_path_len * 5) + 50))
        else:
            self.max_steps_effective = min(self.max_steps, max(35, int(self._initial_path_len * 2.4) + 20))

        self._refresh_obs()
        self._update_episode_meta(initial=True)
        self.episode_meta["hardness"] = self._compute_hardness()
        self.episode_meta["map_recovered"] = False
        self.episode_meta["initial_path_len"] = int(self._initial_path_len)
        self.episode_meta["manhattan"] = int(self._initial_manhattan)

    # ------------------------------------------------------------------
    # 场景几何选择
    # ------------------------------------------------------------------
    def _normal_cells(self) -> List[Tuple[int, int]]:
        assert self.map is not None
        out: List[Tuple[int, int]] = []
        h, w = self.map.height, self.map.width
        dyn = {(e.x, e.y) for e in self.entities}
        for y in range(h):
            for x in range(w):
                if self.map.passable[y, x] and (x, y) not in self.map.portals and (x, y) not in dyn:
                    out.append((x, y))
        return out

    def _select_scenario_start(self) -> None:
        cells = self._normal_cells()
        if not cells:
            raise _RetryScenario("没有可用起点（全是 portal / 动态占位）")
        # 优先选择连通块大的起点，避免小房间完全无目标
        for _ in range(40):
            start = self.rng.choice(cells)
            dist = bfs_distances(self.map, start, hazard_portals=self.map.portals, max_distance=self.max_goal_distance + 5)
            if len(dist) >= 25:
                self.start_pos = start
                self.player_pos = [start[0], start[1]]
                return
        start = self.rng.choice(cells)
        self.start_pos = start
        self.player_pos = [start[0], start[1]]

    def _choose_normal_goal(self, require_portal_near: bool = False) -> Tuple[int, int]:
        assert self.map is not None
        start = self.player_pos
        dist = bfs_distances(
            self.map,
            (start[0], start[1]),
            hazard_portals=self.map.portals,
            dynamic_blocked=self.dynamic_positions,
            max_distance=max(self.min_goal_distance + 3, self.max_goal_distance),
        )
        candidates = [
            p
            for p, d in dist.items()
            if self.min_goal_distance <= d <= self.max_goal_distance
            and p not in self.map.portals
            and p != self.start_pos
        ]
        if not candidates:
            # 放宽下界，仍尽量可达
            candidates = [
                p
                for p, d in dist.items()
                if 3 <= d <= max(self.max_goal_distance + 15, 30)
                and p not in self.map.portals
                and p != self.start_pos
            ]
        if not candidates:
            raise _RetryScenario("找不到普通目标格")
        if require_portal_near and self.map.portals:
            scored = []
            for p in candidates:
                nearest = min(_manhattan(p, q) for q in self.map.portals)
                # 目标靠近 portal，但不在 portal 上；路径会被 Ch9 包围
                scored.append((0 if nearest <= 3 else 1, abs(nearest - 2), abs(dict(dist)[p] - 25), p))
            scored.sort()
            return scored[0][3]
        return self.rng.choice(candidates)

    def _choose_portal_goal(self) -> Tuple[int, int]:
        assert self.map is not None
        portals = sorted(self.map.portals)
        if not portals:
            raise _RetryScenario("地图没有 portal")
        start = self.player_pos
        scored: List[Tuple[int, int, int]] = []
        for p in portals:
            d = _manhattan(p, (start[0], start[1]))
            if self.min_goal_distance <= d <= self.max_goal_distance + 40:
                scored.append((abs(d - 22), -d, p))
        if not scored:
            scored = [(abs(d - 22), -d, p) for p in portals for d in [_manhattan(p, start)]]
        scored.sort()
        # 从前 12 个里随机，避免总是同一门户
        top = scored[: min(12, len(scored))]
        return self.rng.choice(top)[2]

    # ------------------------------------------------------------------
    # 场景搭建
    # ------------------------------------------------------------------
    def _setup_scenario(self) -> None:
        assert self.map is not None
        scenario = self.scenario
        self.intended_portals = set()
        self.hazard_portals = set(self.map.portals)
        self.allow_destroy = False
        self.max_break_cost = 0
        self.submode = scenario

        if scenario in ("static_path", "dynamic_obstacle", "map_recovery", "authorized_break"):
            self.goal = self._choose_normal_goal()
            self.map.goal = self.goal
            # authorized_break 先用“不破障”建立一条真实基准路径，再在路径上
            # 放授权障碍；否则 A* 会顺手穿过多棵既有树，把 1 次破障变成 6 次。
            self.allow_destroy = False
            self.max_break_cost = 0
            self._plan(force=True)
            if self._expert_path is None:
                raise _RetryScenario("普通 A* 不可达")
            if scenario == "dynamic_obstacle":
                self._build_dynamic_scenario()
            elif scenario == "authorized_break":
                self.allow_destroy = True
                self.max_break_cost = 3
                self._build_break_scenario()
            elif scenario == "map_recovery":
                self._recovery_at = max(2, int(round(0.30 * len(self._expert_path))))
            return

        if scenario == "entity_tracking":
            self.goal = self._choose_normal_goal()
            self.map.goal = self.goal
            self._plan(force=True)
            if self._expert_path is None:
                raise _RetryScenario("tracking 初始 A* 不可达")
            return

        if scenario == "portal_approach_and_enter":
            self.goal = self._choose_portal_goal()
            self.intended_portals = {self.goal}
            self.hazard_portals = set(self.map.portals) - {self.goal}
            self.map.goal = self.goal
            self._plan(force=True)
            if self._expert_path is None:
                raise _RetryScenario("portal target A* 不可达")
            self.submode = f"enter:{self.map.portal_kinds.get(self.goal, 'portal')}"
            return

        if scenario == "portal_avoidance_transit":
            self.goal = self._choose_normal_goal(require_portal_near=True)
            self.intended_portals = set()
            self.hazard_portals = set(self.map.portals)
            self.map.goal = self.goal
            self._plan(force=True)
            if self._expert_path is None:
                raise _RetryScenario("portal avoidance A* 不可达")
            self.submode = "hazard_transit"
            return

        raise _RetryScenario(f"未实现场景 {scenario}")

    def _assign_initial_dynamic_entities(self) -> None:
        assert self.map is not None
        snapshot = getattr(self, "_snapshot_dynamic", None)
        if snapshot is None:
            snapshot = self.map.dynamic
        self.entities = []
        # 快照里的真实 NPC / 动物 / 怪物
        ys, xs = np.where(snapshot)
        for x, y in zip(xs.tolist(), ys.tolist()):
            if (x, y) == self.start_pos:
                continue
            self.entities.append(DynamicEntity(x=int(x), y=int(y), kind="npc_snapshot"))
        # 让初始动态实体不堵死起点/目标（必要时清掉目标格上的快照实体）
        self.entities = [e for e in self.entities if e.pos != self.goal or self.scenario == "entity_tracking"]
        self._sync_dynamic()

    def _setup_tracking_entity(self) -> None:
        assert self.map is not None
        gx, gy = self.goal
        old = [e for e in self.entities if e.pos == (gx, gy)]
        self.entities = [e for e in self.entities if e.pos != (gx, gy)]
        ent = old[0] if old else DynamicEntity(gx, gy, "target")
        ent.is_target = True
        ent.x, ent.y = gx, gy
        self.tracking_entity = ent
        self.entities.append(ent)

    def _build_dynamic_scenario(self) -> None:
        assert self.map is not None
        assert self._expert_path
        path = self._expert_path
        candidates = [p for p in path[3:-2] if p not in self.map.portals]
        if not candidates:
            candidates = [p for p in path[1:-1] if p not in self.map.portals]
        if not candidates:
            candidates = [p for p in self._normal_cells() if p != self.start_pos and p != self.goal]
        self.rng.shuffle(candidates)
        n = self.rng.randint(1, 3)
        added = 0
        for p in candidates:
            if added >= n:
                break
            if p in (self.start_pos, self.goal):
                continue
            ent = DynamicEntity(int(p[0]), int(p[1]), self.rng.choice(("slime", "npc", "pet")))
            self.entities.append(ent)
            self._sync_dynamic()
            test = self._plan(force=True)
            if test is None:
                self.entities.pop()
                self._sync_dynamic()
                continue
            added += 1
        self._dynamic_step_k = self.rng.choice((2, 3, 4))
        self._sync_dynamic()
        self._plan(force=True)
        if self._expert_path is None:
            raise _RetryScenario("动态障碍后 A* 不可达")
        self.submode = f"dynamic:{added}"

    def _build_break_scenario(self) -> None:
        assert self.map is not None
        assert self._expert_path
        base_path = list(self._expert_path)
        prefer_detour = self.rng.random() < 0.5
        original = [(x, y) for x, y in base_path]
        goal = self.goal
        start = self.start_pos

        if prefer_detour:
            for _ in range(60):
                if len(original) < 5:
                    break
                idx = self.rng.randrange(2, max(3, len(original) - 2))
                cell = original[idx]
                if cell in (start, goal) or cell in self.map.portals:
                    continue
                snapshot = self._snapshot_cell(cell)
                self._mutate_to_breakable(cell, 5)
                p_no = astar_path(
                    self.map, start, goal, allow_destroy=False, hazard_portals=self.hazard_portals,
                    dynamic_blocked=self.dynamic_positions,
                )
                p_yes = astar_path(
                    self.map, start, goal, allow_destroy=True, max_break_cost=5,
                    hazard_portals=self.hazard_portals, dynamic_blocked=self.dynamic_positions,
                )
                if p_no is not None and p_yes is not None:
                    detour_extra = len(p_no) - len(original)
                    # 短绕路：不破障路径只比原路径多 ≤6 格；破障代价 1+5，明显更贵。
                    if 0 <= detour_extra <= 6:
                        self.max_break_cost = 5
                        self._expert_path = p_no
                        self._distance = max(0, len(p_no) - 1)
                        self.submode = "short_detour"
                        return
                self._restore_cell(cell, snapshot)

        # 没有找到短绕路：换一张更开阔的真实地图重试，避免把 50% 的
        # prefer_detour 局静默降级成 100% must_break。
        if prefer_detour:
            raise _RetryScenario("authorized_break: 没有可用的短绕路候选")

        # must_break：封住目标四周的可破坏障碍，迫使 A*
        self.submode = "must_break"
        self.max_break_cost = 3
        # 优先利用原路径上的瓶颈
        for _ in range(80):
            if len(original) < 4:
                break
            idx = self.rng.randrange(2, max(3, len(original) - 1))
            cell = original[idx]
            if cell in (start, goal) or cell in self.map.portals:
                continue
            snapshot = self._snapshot_cell(cell)
            self._mutate_to_breakable(cell, 3)
            p_no = astar_path(
                self.map, start, goal, allow_destroy=False, hazard_portals=self.hazard_portals,
                dynamic_blocked=self.dynamic_positions,
            )
            p_yes = astar_path(
                self.map, start, goal, allow_destroy=True, max_break_cost=3,
                hazard_portals=self.hazard_portals, dynamic_blocked=self.dynamic_positions,
            )
            if p_no is None and p_yes is not None:
                self._expert_path = p_yes
                self._distance = max(0, len(p_yes) - 1)
                return
            self._restore_cell(cell, snapshot)

        # 最后兜底：把目标四邻全部变成可破坏障碍
        gx, gy = goal
        changed: List[Tuple[Tuple[int, int], Dict[str, Any]]] = []
        for dx, dy in DIRS:
            nx, ny = gx + dx, gy + dy
            if not self.map.in_bounds(nx, ny):
                continue
            if (nx, ny) == start or (nx, ny) in self.map.portals:
                continue
            changed.append(((nx, ny), self._snapshot_cell((nx, ny))))
            self._mutate_to_breakable((nx, ny), 3)
        p_no = astar_path(
            self.map, start, goal, allow_destroy=False, hazard_portals=self.hazard_portals,
            dynamic_blocked=self.dynamic_positions,
        )
        p_yes = astar_path(
            self.map, start, goal, allow_destroy=True, max_break_cost=3,
            hazard_portals=self.hazard_portals, dynamic_blocked=self.dynamic_positions,
        )
        if p_no is not None or p_yes is None:
            for cell, snap in changed:
                self._restore_cell(cell, snap)
            raise _RetryScenario("authorized_break 构造失败")
        self._expert_path = p_yes
        self._distance = max(0, len(p_yes) - 1)

    def _snapshot_cell(self, cell: Tuple[int, int]) -> Dict[str, Any]:
        assert self.map is not None
        x, y = cell
        return {
            "passable": bool(self.map.passable[y, x]),
            "blocked": bool(self.map.blocked[y, x]),
            "interactable": bool(self.map.interactable[y, x]),
            "destructible": bool(self.map.destructible[y, x]),
            "break_cost": float(self.map.break_cost[y, x]),
            "static": self.map.static_channels[:, y, x].copy(),
        }

    def _restore_cell(self, cell: Tuple[int, int], snap: Dict[str, Any]) -> None:
        assert self.map is not None
        x, y = cell
        self.map.passable[y, x] = bool(snap["passable"])
        self.map.blocked[y, x] = bool(snap["blocked"])
        self.map.interactable[y, x] = bool(snap["interactable"])
        self.map.destructible[y, x] = bool(snap["destructible"])
        self.map.break_cost[y, x] = float(snap["break_cost"])
        self.map.rebuild_static()

    def _mutate_to_breakable(self, cell: Tuple[int, int], cost: int) -> None:
        assert self.map is not None
        x, y = cell
        self.map.passable[y, x] = False
        self.map.blocked[y, x] = False
        self.map.destructible[y, x] = True
        self.map.break_cost[y, x] = float(max(1, min(5, int(cost))))
        self.map.rebuild_static()

    # ------------------------------------------------------------------
    # 动态实体
    # ------------------------------------------------------------------
    def _sync_dynamic(self) -> None:
        assert self.map is not None
        self.map.dynamic.fill(False)
        for e in self.entities:
            if self.map.in_bounds(e.x, e.y):
                self.map.dynamic[e.y, e.x] = True

    def _dynamic_block_set(self, include_target: bool = True) -> Set[Tuple[int, int]]:
        out = set()
        for e in self.entities:
            if e.is_target and not include_target:
                continue
            out.add(e.pos)
        return out

    def _move_entities(self) -> bool:
        """随机移动 dynamic_obstacle 实体；保持玩家到目标可达。"""
        if not self.entities:
            return False
        occupied = {e.pos for e in self.entities}
        player = self.player_xy
        moved_any = False
        for ent in list(self.entities):
            if ent.is_target:
                continue
            options: List[Tuple[int, int]] = []
            for dx, dy in DIRS:
                nx, ny = ent.x + dx, ent.y + dy
                if not self.map.in_bounds(nx, ny) or (nx, ny) in occupied:
                    continue
                if (nx, ny) == player or (nx, ny) == self.goal:
                    continue
                if (nx, ny) in self.map.portals:
                    continue
                if not self.map.passable[ny, nx]:
                    continue
                options.append((nx, ny))
            if not options:
                continue
            old = ent.pos
            self.rng.shuffle(options)
            moved = False
            for nx, ny in options:
                ent.x, ent.y = nx, ny
                self._sync_dynamic()
                if self._plan(force=True) is not None:
                    moved = True
                    occupied.discard(old)
                    occupied.add((nx, ny))
                    moved_any = True
                    break
                ent.x, ent.y = old[0], old[1]
                self._sync_dynamic()
            if not moved:
                ent.x, ent.y = old[0], old[1]
                self._sync_dynamic()
        if moved_any:
            self._plan(force=True)
        return moved_any

    def _move_tracking_entity(self) -> bool:
        ent = self.tracking_entity
        if ent is None:
            return False
        player = self.player_xy
        occupied = {e.pos for e in self.entities if e is not ent}
        options: List[Tuple[int, int]] = []
        for dx, dy in DIRS:
            nx, ny = ent.x + dx, ent.y + dy
            if not self.map.in_bounds(nx, ny) or (nx, ny) in occupied:
                continue
            if (nx, ny) == player or (nx, ny) in self.map.portals:
                continue
            if not self.map.passable[ny, nx]:
                continue
            options.append((nx, ny))
        if not options:
            return False
        options.sort(key=lambda p: -_manhattan(p, player))
        # 35% 主动远离，65% 随机游走；始终每步移动，但给专家留出“贴脸 INTERACT”窗口。
        nxt = options[0] if self.rng.random() < 0.35 else self.rng.choice(options)
        old = ent.pos
        ent.x, ent.y = nxt
        self.goal = nxt
        self.map.goal = nxt
        self._sync_dynamic()
        if self._plan(force=True) is None:
            ent.x, ent.y = old[0], old[1]
            self.goal = old
            self.map.goal = old
            self._sync_dynamic()
            self._plan(force=True)
            return False
        self._goal_moved = True
        return True

    # ------------------------------------------------------------------
    # 规划
    # ------------------------------------------------------------------
    def _plan(self, force: bool = False) -> Optional[List[Tuple[int, int]]]:
        assert self.map is not None and self.map.goal is not None
        if not force and self._expert_path is not None:
            return self._expert_path
        hazard = set(self.hazard_portals)
        if self.goal in self.intended_portals:
            hazard.discard(self.goal)
        dynamic = self._dynamic_block_set(include_target=True)
        if self.tracking_entity is not None:
            dynamic.discard(self.goal)
        path = astar_path(
            self.map,
            self.player_xy,
            self.goal,
            allow_destroy=self.allow_destroy,
            max_break_cost=self.max_break_cost,
            hazard_portals=hazard,
            dynamic_blocked=dynamic,
            weighted=True,
        )
        self._expert_path = path
        if path is None:
            self._distance = 100000
        else:
            self._distance = max(0, len(path) - 1)
        return path

    def _advance_path_after_move(self, moved_to: Tuple[int, int]) -> None:
        """若玩家仍沿缓存路径前进，则裁掉路径前缀；否则强制重规划。"""
        if self._expert_path and len(self._expert_path) >= 2 and self._expert_path[1] == moved_to:
            self._expert_path = self._expert_path[1:]
            self._distance = max(0, len(self._expert_path) - 1)
            return
        if self._expert_path and self._expert_path[0] == moved_to:
            self._distance = max(0, len(self._expert_path) - 1)
            return
        self._plan(force=True)

    def _ensure_path(self) -> Optional[List[Tuple[int, int]]]:
        if self._expert_path is None:
            self._plan(force=True)
        if self._expert_path is None:
            return None
        if self._expert_path[0] != self.player_xy:
            self._plan(force=True)
        if self._expert_path is None:
            return None
        if len(self._expert_path) >= 2:
            nxt = self._expert_path[1]
            if nxt in self.hazard_portals and nxt != self.goal:
                self._plan(force=True)
            elif nxt in self.dynamic_positions and nxt != self.goal:
                self._plan(force=True)
            elif not bool(self.map.passable[nxt[1], nxt[0]]) and not bool(self.map.destructible[nxt[1], nxt[0]]):
                self._plan(force=True)
        return self._expert_path

    def _portal_near_ratio(self, path: Sequence[Tuple[int, int]]) -> float:
        if not path or not self.map.portals:
            return 0.0
        near = 0
        for x, y in path:
            if any(abs(x - px) + abs(y - py) <= 2 for px, py in self.map.portals):
                near += 1
        return near / max(1, len(path))

    # ------------------------------------------------------------------
    # 专家
    # ------------------------------------------------------------------
    def expert_action(self) -> Optional[int]:
        """真实 A* 专家动作；A* 不可逃逸时返回 None。"""
        path = self._ensure_path()
        if path is None:
            return None
        if self.player_xy == self.goal:
            return 5
        if self.tracking_entity is not None and _manhattan(self.player_xy, self.tracking_entity.pos) <= 2:
            return 5
        if len(path) < 2:
            return 5 if _manhattan(self.player_xy, self.goal) <= 1 else 6
        nxt = path[1]
        if bool(self.map.destructible[nxt[1], nxt[0]]) and not bool(self.map.passable[nxt[1], nxt[0]]):
            return 4
        dx, dy = nxt[0] - self.player_xy[0], nxt[1] - self.player_xy[1]
        return DIR_ACTION.get((dx, dy), 6)

    def _choose_break_cell(self) -> Optional[Tuple[int, int, float]]:
        assert self.map is not None
        candidates = self.map.breakable_neighbors(self.player_xy, self.max_break_cost)
        if not candidates:
            return None
        # 优先破 A* 路径的下一格，其次是最靠近目标的障碍
        path = self._expert_path
        if path and len(path) >= 2:
            nxt = path[1]
            for c in candidates:
                if (c[0], c[1]) == nxt:
                    return c
        candidates.sort(key=lambda c: (_manhattan((c[0], c[1]), self.goal), c[2]))
        return candidates[0]

    # ------------------------------------------------------------------
    # critical / hardness
    # ------------------------------------------------------------------
    def _is_critical(self, action: int, expert_action: Optional[int]) -> bool:
        assert self.map is not None
        if action in (4, 5):
            return True
        if self._prev_action in (0, 1, 2, 3) and action in (0, 1, 2, 3) and action != self._prev_action:
            return True
        # 3×3 邻域有障碍 / 可破坏 / 非目标 portal / 动态实体
        c = self.window_size // 2
        x, y = self.player_xy
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                nx, ny = x + dx, y + dy
                if not self.map.in_bounds(nx, ny):
                    continue
                if bool(self.map.blocked[ny, nx]) or bool(self.map.destructible[ny, nx]):
                    return True
                if (nx, ny) in self.hazard_portals:
                    return True
                if bool(self.map.dynamic[ny, nx]) and (nx, ny) != self.player_xy:
                    return True
        if self._goal_moved:
            return True
        if expert_action is not None and action != expert_action:
            return True
        return False

    def _compute_hardness(self) -> str:
        detour_ratio = float(self._initial_path_len) / max(1, self._initial_manhattan)
        # 真实地图整体墙率极高（洞穴/室内常 >70%），用整图密度会把所有局都判 hard。
        # 这里用“初始 A* 路径附近的局部障碍密度”，更贴近这条轨迹的实际难度。
        path = getattr(self, "_initial_path", []) or []
        local_obstacle = 0
        for x, y in path:
            hit = False
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    nx, ny = x + dx, y + dy
                    if not self.map.in_bounds(nx, ny):
                        continue
                    if bool(self.map.blocked[ny, nx]) or bool(self.map.destructible[ny, nx]):
                        hit = True
                        break
                if hit:
                    break
            if hit:
                local_obstacle += 1
        obstacle_density = local_obstacle / max(1, len(path))
        portal_ratio = float(self._initial_portal_near_ratio)
        hard = (
            detour_ratio >= 1.60
            or obstacle_density >= 0.85
            or portal_ratio >= 0.20
            or self._breaks > 0
            or len(self.entities) >= 3
        )
        if hard:
            return "hard"
        medium = (
            detour_ratio >= 1.25
            or obstacle_density >= 0.55
            or portal_ratio >= 0.08
            or len(self.entities) > 0
            or self.tracking_entity is not None
        )
        return "medium" if medium else "easy"

    # ------------------------------------------------------------------
    # 观测
    # ------------------------------------------------------------------
    def _sync_map_runtime(self) -> None:
        assert self.map is not None
        self._sync_dynamic()
        self.map.player_pos = self.player_xy
        self.map.goal = self.goal
        path = self._expert_path
        if path:
            self.map.waypoint = project_lookahead_waypoint(path, self.player_xy, self.visibility_radius)
        else:
            self.map.waypoint = self.goal

    def _refresh_obs(self, rebuild: bool = True) -> None:
        assert self.map is not None
        self._sync_map_runtime()
        if rebuild:
            self.full_11ch = build_11ch_map(self.map, self.intended_portals, self.visit_heatmap)
        x, y = self.player_xy
        self.obs = extract_ego_11ch_window(self.full_11ch, x, y, self.window_size)
        if self.map.waypoint is None:
            self.map.waypoint = self.goal
        self.flags = build_policy_flags_v3(
            self.player_xy,
            self.map.waypoint,
            self.goal,
            self.allow_destroy,
            self.max_break_cost,
            self.tracking_entity is not None,
            self.goal in self.map.portals,
        )
        self.action_mask = compute_action_mask_v3(
            self.map,
            x,
            y,
            self.allow_destroy,
            self.max_break_cost,
            self.hazard_portals,
        )
        # 追踪移动实体允许 2 格内 INTERACT（捕捉宠物/动物），其它目标仍为贴脸 1 格。
        if self.tracking_entity is not None and _manhattan(self.player_xy, self.tracking_entity.pos) <= 2:
            self.action_mask[5] = 1.0

    def _update_episode_meta(self, initial: bool = False) -> None:
        self.episode_meta = {
            "scenario": self.scenario,
            "map": self.map_name,
            "map_size": [self.width, self.height],
            "submode": self.submode,
            "start": [int(self.start_pos[0]), int(self.start_pos[1])],
            "goal": [int(self.goal[0]), int(self.goal[1])],
            "allow_destroy": bool(self.allow_destroy),
            "max_break_cost": int(self.max_break_cost),
            "is_tracking_entity": bool(self.tracking_entity is not None),
            "is_entering_portal": bool(self.goal in self.map.portals),
            "portals": len(self.map.portals),
            "intended_portals": len(self.intended_portals),
            "hazard_portals": len(self.hazard_portals),
            "dynamic_entities": len(self.entities),
            "steps": int(self.steps),
            "breaks": int(self._breaks),
            "portal_missteps": int(self._portal_missteps),
            "success": bool(self.success),
            "done": bool(self.done),
            "hardness": self.episode_meta.get("hardness") if self.episode_meta else None,
            "initial_path_len": int(self._initial_path_len),
            "manhattan": int(self._initial_manhattan),
            "portal_near_ratio": round(float(self._initial_portal_near_ratio), 4),
            "detour_ratio": round(float(self._initial_path_len) / max(1, self._initial_manhattan), 4),
            "map_recovered": bool(self.episode_meta.get("map_recovered", False)) if self.episode_meta else False,
        }

    # ------------------------------------------------------------------
    # step
    # ------------------------------------------------------------------
    def step(self, action: int) -> Tuple[np.ndarray, float, bool, bool, Dict[str, Any]]:
        if self.done:
            info = dict(self.episode_meta)
            info.setdefault("is_critical", False)
            return self.obs, 0.0, True, True, info

        action = int(action)
        if action < 0 or action > 6:
            action = 6
        expert = self.expert_action()
        self._last_expert_action = expert
        critical = self._is_critical(action, expert)
        self._last_critical = critical
        # 走 30% 后暂时把 recovery 标记留到移动后处理
        phi_before = -float(self._distance)
        event_penalty = 0.0
        break_used = 0.0
        moved = False
        terminated = False
        truncated = False
        failure_reason: Optional[str] = None
        self._goal_moved = False
        recovery_triggered = False

        # 目标在 INTERACT 前先略过；动作执行
        if action in (0, 1, 2, 3):
            dx, dy = DIRS[action]
            nx, ny = self.player_xy[0] + dx, self.player_xy[1] + dy
            if not self.map.in_bounds(nx, ny):
                event_penalty -= 0.5
            elif (nx, ny) in self.hazard_portals and (nx, ny) != self.goal:
                # 允许真正踩入，才能产生“误踩非目标 Warp”失败样本 / 评估指标
                self.player_pos = [nx, ny]
                moved = True
                self._portal_missteps += 1
                self.success = False
                self.done = True
                terminated = True
                failure_reason = "portal_misstep"
                event_penalty -= 5.0
            elif bool(self.map.dynamic[ny, nx]) and (nx, ny) != self.goal:
                # 动态实体 / 追踪目标之外的实体
                event_penalty -= 0.5
            elif not bool(self.map.passable[ny, nx]):
                # 永久墙 or 尚未破的障碍
                event_penalty -= 0.5
            else:
                self.player_pos = [nx, ny]
                moved = True
                if (nx, ny) == self.goal:
                    self.success = True
                    self.done = True
                    terminated = True
        elif action == 4:
            cell = self._choose_break_cell()
            if cell is None:
                event_penalty -= 0.5
            else:
                bx, by, cost = cell
                self.map.passable[by, bx] = True
                self.map.blocked[by, bx] = False
                self.map.destructible[by, bx] = False
                self.map.break_cost[by, bx] = 0.0
                self.map.rebuild_static()
                self._breaks += 1
                break_used = float(cost)
                self._break_spent += float(cost)
                self._plan(force=True)
        elif action == 5:
            if self.tracking_entity is not None and _manhattan(self.player_xy, self.tracking_entity.pos) <= 2:
                self.success = True
                self.done = True
                terminated = True
            elif _manhattan(self.player_xy, self.goal) <= 1:
                self.success = True
                self.done = True
                terminated = True
        else:  # WAIT
            pass

        self.steps += 1

        # 访问足迹：全局 0.9 衰减，当前格 +1
        if moved:
            self.visit_heatmap *= 0.9
            x, y = self.player_xy
            if self.map.in_bounds(x, y):
                self.visit_heatmap[y, x] += 1.0
        elif self.steps % 2 == 0:
            self.visit_heatmap *= 0.9

        if not self.done:
            # 动态障碍每 k 步移动；追踪目标每步移动
            if self.scenario == "dynamic_obstacle" and self.steps % max(1, self._dynamic_step_k) == 0:
                if self._move_entities():
                    self._plan(force=True)
            if self.tracking_entity is not None:
                self._move_tracking_entity()
            # map_recovery：走 30% 后改变地图并重规划
            if self.scenario == "map_recovery" and not self._recovered and self.steps >= self._recovery_at:
                recovery_triggered = self._apply_map_recovery()
                if recovery_triggered:
                    self._recovered = True

        self._sync_dynamic()
        if moved and not self.done:
            self._advance_path_after_move((int(self.player_pos[0]), int(self.player_pos[1])))
        elif not self.done:
            if self._expert_path is None or self._expert_path[0] != self.player_xy:
                self._plan(force=True)

        if self.done:
            if not self.success and failure_reason is None:
                failure_reason = "timeout"
            phi_after = 0.0 if self.success else -float(self._distance)
        else:
            if self.steps >= self.max_steps_effective:
                self.done = True
                truncated = True
                failure_reason = "truncated"
                phi_after = -float(self._distance)
            else:
                phi_after = -float(self._distance)

        reward = phi_after - phi_before - 0.4 * break_used - 0.05 + event_penalty
        if critical or recovery_triggered:
            self._last_critical = True

        self._refresh_obs(rebuild=True)
        self._update_episode_meta()
        self.episode_meta["is_critical"] = bool(self._last_critical)
        self.episode_meta["failure_reason"] = failure_reason
        self.episode_meta["map_recovered"] = bool(self._recovered)
        if self.done:
            self.episode_meta["hardness"] = self._compute_hardness()
        else:
            self.episode_meta["hardness"] = self._compute_hardness()

        info = dict(self.episode_meta)
        info["is_critical"] = bool(self._last_critical)
        info["expert_action"] = expert
        info["action"] = action
        info["distance"] = int(self._distance)
        info["reward"] = float(reward)
        info["moved"] = bool(moved)
        info["break_cost"] = float(break_used)
        info["failure_reason"] = failure_reason
        info["recovery_triggered"] = bool(recovery_triggered)
        self._last_info = info
        self._prev_action = action
        return self.obs, float(reward), bool(terminated), bool(truncated), info

    def _apply_map_recovery(self) -> bool:
        """在剩余路径上加入 1–2 个永久新障碍，并保证仍有绕路。"""
        assert self.map is not None
        if not self._expert_path or len(self._expert_path) < 4:
            return False
        path = self._expert_path
        candidates = [p for p in path[3:-2] if p not in self.map.portals and p != self.goal]
        if not candidates:
            candidates = [p for p in path[2:] if p not in self.map.portals and p != self.goal]
        if not candidates:
            return False
        self.rng.shuffle(candidates)
        changed: List[Tuple[Tuple[int, int], Dict[str, Any]]] = []
        for p in candidates[: min(6, len(candidates))]:
            snap = {
                "passable": bool(self.map.passable[p[1], p[0]]),
                "blocked": bool(self.map.blocked[p[1], p[0]]),
                "destructible": bool(self.map.destructible[p[1], p[0]]),
                "break_cost": float(self.map.break_cost[p[1], p[0]]),
                "interactable": bool(self.map.interactable[p[1], p[0]]),
            }
            self.map.passable[p[1], p[0]] = False
            self.map.blocked[p[1], p[0]] = True
            self.map.destructible[p[1], p[0]] = False
            self.map.break_cost[p[1], p[0]] = 0.0
            self.map.rebuild_static()
            p2 = astar_path(
                self.map, self.player_xy, self.goal, allow_destroy=False,
                hazard_portals=self.hazard_portals, dynamic_blocked=self.dynamic_positions,
            )
            if p2 is not None and len(p2) >= 3:
                changed.append((p, snap))
                self._expert_path = p2
                self._distance = max(0, len(p2) - 1)
                if len(changed) >= 2:
                    break
            else:
                self._restore_cell(p, snap)
        if not changed:
            return False
        self._plan(force=True)
        return self._expert_path is not None

    # ------------------------------------------------------------------
    # 其它便利
    # ------------------------------------------------------------------
    def get_action_mask(self) -> np.ndarray:
        return self.action_mask.copy()

    def render_ascii(self, radius: int = 12) -> str:
        if self.map is None:
            return ""
        x0, x1 = max(0, self.player_xy[0] - radius), min(self.width, self.player_xy[0] + radius + 1)
        y0, y1 = max(0, self.player_xy[1] - radius), min(self.height, self.player_xy[1] + radius + 1)
        chars = []
        for y in range(y0, y1):
            row = []
            for x in range(x0, x1):
                if (x, y) == self.player_xy:
                    row.append("P")
                elif (x, y) == self.goal:
                    row.append("G")
                elif (x, y) in self.hazard_portals:
                    row.append("X")
                elif bool(self.map.dynamic[y, x]):
                    row.append("E")
                elif bool(self.map.destructible[y, x]):
                    row.append("b")
                elif bool(self.map.blocked[y, x]):
                    row.append("#")
                elif bool(self.map.interactable[y, x]):
                    row.append("i")
                else:
                    row.append(".")
            chars.append("".join(row))
        return "\n".join(chars)

    def close(self) -> None:
        self.done = True


def available_scenarios() -> Tuple[str, ...]:
    return SCENARIOS_V3


__all__ = [
    "ACTIONS",
    "DIRS",
    "SCENARIOS_V3",
    "RealMapV3",
    "RealMapV3Pool",
    "RealMoveEnvV3",
    "astar_path",
    "bfs_distances",
    "build_11ch_map",
    "build_policy_flags_v3",
    "compute_action_mask_v3",
    "extract_ego_11ch_window",
    "load_real_map",
    "project_lookahead_waypoint",
]
