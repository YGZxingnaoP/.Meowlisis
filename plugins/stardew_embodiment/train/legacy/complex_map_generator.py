# -*- coding: utf-8 -*-
"""
complex_map_generator.py
专治 MoveDecision 在玩具地图上「假 100% (125/125)」的复杂多地形 2D 生成器！

为什么旧版 sim_env_2d.py 会轻松刷出 100%？
因为旧地图只有 14x10 空地 + 一条直墙或 14% 随机散点，2D CNN 只要学「朝目标方向直走」就能蒙对。
真实星露谷（农场 80x65、小镇 120x110、矿洞、煤矿森林、谷仓）充满：
  1. farm_fenced_plots       围栏农田 + 作物行 + 1格木门 + 碎石/木桩
  2. mine_cavern_chokepoints 矿洞多洞室 + 窄走廊 + 碎石堆/大矿岩 + 巡逻史莱姆（50% 必破 / 50% 短绕路）
  3. town_buildings_plaza    鹈鹕镇矩形建筑群 + 花坛 + 1格窄巷 + 多名动态 NPC
  4. forest_river_bridges    煤矿森林弯曲河流 + 窄木桥瓶颈 + 密集树林
  5. u_trap_culdesac         经典深 U 形 / 回字形死胡同陷阱（专治贪心 2D CNN 原地鬼畜）
  6. indoor_rooms_doorways   多房间墙隔断 + 1格门洞 + 饲料槽/动物群

额外解决 Sim-to-Real 尺寸错位：
  内置 extract_ego_window(grid, player_pos, target_pos, window_size=21)：
  无论真实游戏地图是 18x14 还是 80x65，都裁剪为以玩家为中心的固定 (8, 21, 21) 局部视野，
  并将视野外目标的方向投影到 Ch7 边缘，彻底让 ONNX 模型无缝适配任意真实星露谷大地图！
"""
from __future__ import annotations

import heapq
import random
from typing import Any, Dict, List, Optional, Tuple

ARCHETYPES = (
    "farm_fenced_plots",
    "mine_cavern_chokepoints",
    "town_buildings_plaza",
    "forest_river_bridges",
    "u_trap_culdesac",
    "indoor_rooms_doorways",
)

DIRS = ((0, -1), (0, 1), (-1, 0), (1, 0))


def _make_empty_grid(w: int, h: int) -> List[List[List[float]]]:
    """创建 8 通道 (8, H, W) 纯 Python 浮点网格（零依赖，可直接转 np.asarray(..., dtype=np.float32)）。"""
    grid = [[[0.0 for _ in range(w)] for _ in range(h)] for _ in range(8)]
    for y in range(h):
        for x in range(w):
            grid[0][y][x] = 1.0  # Ch0: passable
    return grid


def _set_wall(grid: List[List[List[float]]], x: int, y: int) -> None:
    grid[0][y][x] = 0.0
    grid[1][y][x] = 1.0  # collision
    grid[2][y][x] = 0.0  # interactable
    grid[4][y][x] = 0.0  # destructible
    grid[5][y][x] = 0.0  # break_cost


def _set_breakable(
    grid: List[List[List[float]]],
    x: int,
    y: int,
    break_cost_norm: float = 0.4,
    obj_density: float = 0.7,
) -> None:
    grid[0][y][x] = 0.4  # conditional
    grid[1][y][x] = 1.0  # collision=True（绝不被 interactable 覆盖）
    grid[2][y][x] = 1.0  # interactable=True
    grid[3][y][x] = obj_density
    grid[4][y][x] = 1.0  # destructible=True
    grid[5][y][x] = break_cost_norm


def _clear_cell(grid: List[List[List[float]]], x: int, y: int) -> None:
    grid[0][y][x] = 1.0
    for ch in (1, 2, 3, 4, 5, 6):
        grid[ch][y][x] = 0.0


def _set_dynamic_entity(grid: List[List[List[float]]], x: int, y: int, interactable: bool = True) -> None:
    grid[0][y][x] = 0.0
    grid[1][y][x] = 1.0
    grid[2][y][x] = 1.0 if interactable else 0.0
    grid[6][y][x] = 1.0


def _border_walls(grid: List[List[List[float]]], w: int, h: int) -> None:
    for x in range(w):
        _set_wall(grid, x, 0)
        _set_wall(grid, x, h - 1)
    for y in range(h):
        _set_wall(grid, 0, y)
        _set_wall(grid, w - 1, y)


def verify_map_solvable(
    grid: List[List[List[float]]],
    start: Tuple[int, int],
    goal: Tuple[int, int],
    allow_destroy: bool,
) -> Optional[Dict[str, Any]]:
    """
    A* 可解性硬校验器：
    - 禁止任何死图进入训练集；
    - 同时统计最优路径步数与实际破障次数，供生成后验收（区分 must_break 与 prefer_detour）。
    """
    h = len(grid[0])
    w = len(grid[0][0])
    pq: List[Tuple[float, float, Tuple[int, int]]] = [(0.0, 0.0, start)]
    g_map: Dict[Tuple[int, int], float] = {start: 0.0}
    came: Dict[Tuple[int, int], Tuple[int, int]] = {}
    closed = set()

    while pq:
        _, g, cur = heapq.heappop(pq)
        if cur in closed:
            continue
        closed.add(cur)
        if abs(cur[0] - goal[0]) + abs(cur[1] - goal[1]) <= 1:
            path = [cur]
            while cur in came:
                cur = came[cur]
                path.append(cur)
            path.reverse()
            breaks = sum(1 for (px, py) in path[1:] if grid[1][py][px] > 0.5 and grid[4][py][px] > 0.5)
            return {"steps": len(path) - 1, "cost": round(g, 2), "breaks": breaks, "path": path}

        for dx, dy in DIRS:
            nx, ny = cur[0] + dx, cur[1] + dy
            if not (0 <= nx < w and 0 <= ny < h) or (nx, ny) in closed:
                continue
            step_cost = 1.0
            if grid[1][ny][nx] > 0.5:
                if allow_destroy and grid[4][ny][nx] > 0.5:
                    step_cost = 2.0 + grid[5][ny][nx] * 10.0
                else:
                    continue
            ng = g + step_cost
            if ng < g_map.get((nx, ny), 1e9):
                g_map[(nx, ny)] = ng
                came[(nx, ny)] = cur
                heapq.heappush(pq, (ng + abs(nx - goal[0]) + abs(ny - goal[1]), ng, (nx, ny)))
    return None


def generate_complex_map(
    archetype: str,
    width: int = 24,
    height: int = 18,
    allow_destroy: bool = False,
    seed: Optional[int] = None,
) -> Dict[str, Any]:
    """
    生成保证可解的复杂星露谷 2D 地形样本（支持 6 类原型 + 变尺寸 + 动态实体列表）。
    若随机生成的局部地形被意外封死，自动重试最多 12 次，绝不产出死图。
    """
    rng = random.Random(seed)
    if archetype not in ARCHETYPES:
        raise ValueError(f"未知地形原型 {archetype}，可选：{ARCHETYPES}")

    for attempt in range(12):
        grid = _make_empty_grid(width, height)
        _border_walls(grid, width, height)
        dynamic_entities: List[Dict[str, Any]] = []
        submode = "standard"

        if archetype == "farm_fenced_plots":
            # 围栏农田 + 作物行 + 1 格木门入口 + 散落树桩/碎石（测试不乱砸围栏）
            fx1, fx2 = 4, width - 5
            fy1, fy2 = 3, height - 4
            gate_y = rng.randint(fy1 + 1, fy2 - 1)
            for x in range(fx1, fx2 + 1):
                _set_wall(grid, x, fy1)
                _set_wall(grid, x, fy2)
            for y in range(fy1, fy2 + 1):
                if y != gate_y:
                    _set_wall(grid, fx1, y)
                if y != height - 1 - gate_y:
                    _set_wall(grid, fx2, y)
            # 农田内部作物行与洒水器/石块
            for y in range(fy1 + 2, fy2 - 1, 2):
                for x in range(fx1 + 2, fx2 - 1):
                    if x % 4 == 0:
                        _set_wall(grid, x, y)  # 洒水器/稻草人（不可破坏）
                    elif rng.random() < 0.25:
                        _set_breakable(grid, x, y, break_cost_norm=0.25)
            # 门口可能有一块可破树枝或直接畅通
            if allow_destroy and rng.random() < 0.5:
                _set_breakable(grid, fx1, gate_y, break_cost_norm=0.35)
                submode = "must_break"
            else:
                _clear_cell(grid, fx1, gate_y)
                submode = "prefer_detour"
            player_pos = (2, rng.randint(2, height - 3))
            target_pos = (rng.randint(fx1 + 2, fx2 - 2), rng.randint(fy1 + 1, fy2 - 1))

        elif archetype == "mine_cavern_chokepoints":
            # 矿洞洞穴：先填充岩石，再挖出 3 个互相连通的洞室与窄通道
            for y in range(1, height - 1):
                for x in range(1, width - 1):
                    _set_wall(grid, x, y)
            rooms = [
                (2, 2, width // 3, height - 3),
                (width // 3 + 1, 2, (2 * width) // 3, height - 3),
                ((2 * width) // 3 + 1, 2, width - 3, height - 3),
            ]
            for x1, y1, x2, y2 in rooms:
                rx1 = rng.randint(x1, max(x1, x1 + 1))
                ry1 = rng.randint(y1, max(y1, y1 + 2))
                rx2 = rng.randint(min(x2, x2 - 1), x2)
                ry2 = rng.randint(min(y2, y2 - 2), y2)
                for y in range(ry1, ry2 + 1):
                    for x in range(rx1, rx2 + 1):
                        _clear_cell(grid, x, y)
            # 用两条通道连接 3 个洞室：50% 封死主通道留矿石（must_break），50% 另开一条短绕路通道（prefer_detour）
            corridor_y1 = height // 2
            corridor_y2 = max(3, corridor_y1 - 3)
            for x in range(3, width - 3):
                _clear_cell(grid, x, corridor_y1)
            prefer_detour = rng.random() < 0.5
            submode = "prefer_detour" if prefer_detour else "must_break"
            if prefer_detour:
                for x in range(3, width - 3):
                    _clear_cell(grid, x, corridor_y2)
                for y in range(corridor_y2, corridor_y1 + 1):
                    _clear_cell(grid, width // 3 - 1, y)
                    _clear_cell(grid, (2 * width) // 3 + 1, y)
            # 在主通道放可破坏矿石
            if allow_destroy:
                _set_breakable(grid, width // 2, corridor_y1, break_cost_norm=0.7 if prefer_detour else 0.3)
            # 散落碎石与 2 只巡逻史莱姆
            for _ in range(int(width * height * 0.08)):
                rx, ry = rng.randint(2, width - 3), rng.randint(2, height - 3)
                if grid[1][ry][rx] < 0.5 and rng.random() < 0.6:
                    _set_breakable(grid, rx, ry, break_cost_norm=rng.choice([0.2, 0.45, 0.8]))
            player_pos = (3, corridor_y1)
            target_pos = (width - 4, corridor_y1)
            for i in range(2):
                sx, sy = rng.randint(width // 3, width - 5), corridor_y1
                if (sx, sy) not in (player_pos, target_pos):
                    _set_dynamic_entity(grid, sx, sy, interactable=True)
                    dynamic_entities.append({"id": f"slime_{i}", "kind": "monster", "position": [sx, sy]})

        elif archetype == "town_buildings_plaza":
            # 鹈鹕镇矩形建筑群 + 1~2 格窄巷 + 中央花坛 + 3 名移动 NPC
            buildings = [
                (3, 2, 7, 6),
                (width - 8, 2, width - 3, 6),
                (3, height - 7, 7, height - 3),
                (width - 8, height - 7, width - 3, height - 3),
                (width // 2 - 2, height // 2 - 1, width // 2 + 2, height // 2 + 1),  # 中心花坛
            ]
            for x1, y1, x2, y2 in buildings:
                for y in range(max(1, y1), min(height - 1, y2 + 1)):
                    for x in range(max(1, x1), min(width - 1, x2 + 1)):
                        _set_wall(grid, x, y)
            player_pos = (2, height - 2)
            target_pos = (width - 2, 2)
            for idx, npc_name in enumerate(("penny", "lewis", "abigail")):
                nx, ny = rng.randint(8, width - 9), rng.randint(2, height - 3)
                if grid[1][ny][nx] < 0.5 and (nx, ny) not in (player_pos, target_pos):
                    _set_dynamic_entity(grid, nx, ny, interactable=True)
                    dynamic_entities.append({"id": f"npc_{npc_name}_{idx}", "kind": "npc", "position": [nx, ny]})

        elif archetype == "forest_river_bridges":
            # 煤矿森林 S 形河流 + 1~2 座窄木桥 + 密集树林
            bridge_y1 = rng.randint(3, height // 2)
            bridge_y2 = rng.randint(height // 2 + 1, height - 4)
            for y in range(1, height - 1):
                river_x = width // 2 + (1 if (y // 3) % 2 == 0 else -1)
                for dx in (0, 1):
                    rx = max(2, min(width - 3, river_x + dx))
                    if y not in (bridge_y1, bridge_y2):
                        _set_wall(grid, rx, y)
            # 树林（可破坏但成本高，不授权绝不能砍）
            for _ in range(int(width * height * 0.16)):
                tx, ty = rng.randint(2, width - 3), rng.randint(2, height - 3)
                if grid[1][ty][tx] < 0.5 and abs(tx - width // 2) > 2:
                    _set_breakable(grid, tx, ty, break_cost_norm=0.6)
            player_pos = (2, rng.randint(2, height - 3))
            target_pos = (width - 3, rng.randint(2, height - 3))

        elif archetype == "u_trap_culdesac":
            # 深 U 形陷阱：目标在 U 形墙另一侧，直线方向完全被包死，必须先往反方向退出来绕行！
            mid_x = width // 2
            top_y, bot_y = 3, height - 4
            for y in range(top_y, bot_y + 1):
                _set_wall(grid, mid_x, y)
            # 上下两条长臂把玩家兜住，逼迫模型先向左后退再绕出
            arm_len = max(4, width // 4)
            for x in range(mid_x - arm_len, mid_x):
                _set_wall(grid, x, top_y)
                _set_wall(grid, x, bot_y)
            player_pos = (mid_x - 2, height // 2)
            target_pos = (min(width - 3, mid_x + 4), height // 2)
            submode = "anti_greedy_u_trap"

        else:  # indoor_rooms_doorways
            # 多房间隔断墙 + 仅 1 格门洞
            split_x1 = width // 3
            split_x2 = (2 * width) // 3
            door1_y = rng.randint(2, height - 3)
            door2_y = rng.randint(2, height - 3)
            for y in range(1, height - 1):
                if y != door1_y:
                    _set_wall(grid, split_x1, y)
                if y != door2_y:
                    _set_wall(grid, split_x2, y)
            # 房间内饲料槽/机器障碍
            for _ in range(int(width * height * 0.08)):
                ox, oy = rng.randint(2, width - 3), rng.randint(2, height - 3)
                if ox not in (split_x1 - 1, split_x1, split_x1 + 1, split_x2 - 1, split_x2, split_x2 + 1):
                    _set_wall(grid, ox, oy)
            player_pos = (2, rng.randint(2, height - 3))
            target_pos = (width - 3, rng.randint(2, height - 3))

        # 清理起终点，标好目标与 Ch7
        _clear_cell(grid, player_pos[0], player_pos[1])
        _clear_cell(grid, target_pos[0], target_pos[1])
        grid[1][target_pos[1]][target_pos[0]] = 1.0  # 目标物体占格
        grid[2][target_pos[1]][target_pos[0]] = 1.0  # 目标可交互
        grid[7][player_pos[1]][player_pos[0]] = 1.0
        grid[7][target_pos[1]][target_pos[0]] = 0.6

        sol = verify_map_solvable(grid, player_pos, target_pos, allow_destroy=allow_destroy)
        if sol is not None and sol["steps"] >= 4:
            return {
                "archetype": archetype,
                "submode": submode,
                "width": width,
                "height": height,
                "allow_destroy": allow_destroy,
                "player_pos": list(player_pos),
                "target_pos": list(target_pos),
                "dynamic_entities": dynamic_entities,
                "astar_solution": {"steps": sol["steps"], "cost": sol["cost"], "breaks": sol["breaks"]},
                "grid_2d": grid,
            }

    raise RuntimeError(f"连续 12 次未能生成可解的 {archetype} 地图，请放宽尺寸")


def extract_ego_window(
    grid: List[List[List[float]]],
    player_pos: Tuple[int, int],
    target_pos: Tuple[int, int],
    window_size: int = 21,
) -> List[List[List[float]]]:
    """
    Sim-to-Real 核心解药：把任意尺寸星露谷地图（哪怕 80x65 农场）裁剪为以玩家为中心的固定 (8, W, W) 窗口！
    - 越界区域一律填为不可通行墙 (Ch0=0, Ch1=1)；
    - 玩家永远在中心 (half, half)，Ch7 填 1.0；
    - 若目标在视野外，沿玩家→目标方向投影到窗口最外圈（Ch7 填 0.6），让小模型在超大地图也能定向导航！
    """
    assert window_size % 2 == 1, "window_size 必须为奇数（推荐 17 或 21）"
    half = window_size // 2
    h = len(grid[0])
    w = len(grid[0][0])
    px, py = player_pos
    tx, ty = target_pos

    out = [[[0.0 for _ in range(window_size)] for _ in range(window_size)] for _ in range(8)]
    for wy in range(window_size):
        gy = py - half + wy
        for wx in range(window_size):
            gx = px - half + wx
            if 0 <= gx < w and 0 <= gy < h:
                for ch in range(7):
                    out[ch][wy][wx] = grid[ch][gy][gx]
            else:
                out[0][wy][wx] = 0.0
                out[1][wy][wx] = 1.0  # 地图边界外视为不可通行

    out[7][half][half] = 1.0  # 玩家固定居中
    rel_x = max(-half, min(half, tx - px))
    rel_y = max(-half, min(half, ty - py))
    out[7][half + rel_y][half + rel_x] = 0.6  # 目标（或在视野外时的边缘方向投影）
    return out


def render_ascii(sample: Dict[str, Any]) -> str:
    grid = sample["grid_2d"]
    w, h = sample["width"], sample["height"]
    px, py = sample["player_pos"]
    tx, ty = sample["target_pos"]
    rows = []
    for y in range(h):
        line = []
        for x in range(w):
            if (x, y) == (px, py):
                line.append("P")
            elif (x, y) == (tx, ty):
                line.append("T")
            elif grid[6][y][x] > 0.5:
                line.append("E")
            elif grid[4][y][x] > 0.5:
                line.append("*")  # 可破坏障碍
            elif grid[1][y][x] > 0.5:
                line.append("#")  # 永久墙/河/建筑
            else:
                line.append(".")
        rows.append("".join(line))
    return "\n".join(rows)


if __name__ == "__main__":
    print("=== 复杂 2D 地图生成器自检（6 类星露谷地形 + A* 可解性 + 21x21 自我中心窗口）===")
    for idx, arch in enumerate(ARCHETYPES):
        allow_break = arch in ("mine_cavern_chokepoints", "farm_fenced_plots")
        sample = generate_complex_map(arch, width=22, height=14, allow_destroy=allow_break, seed=2026 + idx)
        ego = extract_ego_window(
            sample["grid_2d"],
            (sample["player_pos"][0], sample["player_pos"][1]),
            (sample["target_pos"][0], sample["target_pos"][1]),
            window_size=21,
        )
        assert len(ego) == 8 and len(ego[0]) == 21 and len(ego[0][0]) == 21
        sol = sample["astar_solution"]
        print(
            f"[PASS] {arch:24s} | submode={sample['submode']:18s} | "
            f"A* steps={sol['steps']:2d}, breaks={sol['breaks']}, ego=(8,21,21)"
        )
    print("\n--- 示例地形预览：u_trap_culdesac (P=玩家 T=目标 #=墙 *=可破 E=动态实体) ---")
    print(render_ascii(generate_complex_map("u_trap_culdesac", width=22, height=12, allow_destroy=False, seed=77)))
