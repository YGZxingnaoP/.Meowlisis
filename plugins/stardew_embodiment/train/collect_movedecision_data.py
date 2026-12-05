# -*- coding: utf-8 -*-
"""MoveDecision 轨迹采集：优先使用真实地图池，找不到真实数据时才退回旧 2D 模拟。

真实地图来自 datasets/real_world/maps/*.json（游戏内 WorldDump 导出）。
每条轨迹记录：真实地图名/尺寸、初始位置、目标、每一步动作、碰撞、破障、最终结果。
"""
from __future__ import annotations

import argparse
import heapq
import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

try:
    from real_map_pool import RealMapPool
    from real_env_2d import RealStardewMove2DEnv
except ImportError:
    RealMapPool = None
    RealStardewMove2DEnv = None

from sim_env_2d import ACTIONS, DIRS, StardewMove2DEnv

SCENARIOS = (
    "static_path",
    "dynamic_obstacle",
    "entity_tracking",
    "authorized_break",
    "map_recovery",
)


def astar_next_action(
    grid: np.ndarray,
    start: Tuple[int, int],
    goal: Tuple[int, int],
    allow_destroy: bool,
) -> int:
    _, h, w = grid.shape
    target_blocked = grid[1, goal[1], goal[0]] > 0.5
    if target_blocked and abs(start[0] - goal[0]) + abs(start[1] - goal[1]) == 1:
        return 5  # 只有目标格不可站立时才在相邻格交互；空地目标要走上去
    if not target_blocked and start == goal:
        return 6

    heap: List[Tuple[float, float, Tuple[int, int]]] = [(0.0, 0.0, start)]
    came: Dict[Tuple[int, int], Tuple[int, int]] = {}
    g_map: Dict[Tuple[int, int], float] = {start: 0.0}
    closed = set()

    while heap:
        _, g, curr = heapq.heappop(heap)
        if curr in closed:
            continue
        closed.add(curr)
        reached = (
            abs(curr[0] - goal[0]) + abs(curr[1] - goal[1]) == 1
            if target_blocked
            else curr == goal
        )
        if reached:
            path = [curr]
            while curr in came:
                curr = came[curr]
                path.append(curr)
            path.reverse()
            if len(path) < 2:
                return 5
            nx, ny = path[1]
            if grid[1, ny, nx] > 0.5 and allow_destroy and grid[4, ny, nx] > 0.5:
                return 4  # BREAK_OBSTACLE
            dx, dy = nx - start[0], ny - start[1]
            for aid, (ddx, ddy) in DIRS.items():
                if (ddx, ddy) == (dx, dy):
                    return aid
            return 6

        for dx, dy in DIRS.values():
            nx, ny = curr[0] + dx, curr[1] + dy
            if not (0 <= nx < w and 0 <= ny < h) or (nx, ny) in closed:
                continue
            cost = 1.0
            if grid[1, ny, nx] > 0.5:
                if allow_destroy and grid[4, ny, nx] > 0.5:
                    cost = 2.0 + float(grid[5, ny, nx]) * 10.0
                else:
                    continue
            ng = g + cost
            if ng < g_map.get((nx, ny), float("inf")):
                g_map[(nx, ny)] = ng
                came[(nx, ny)] = curr
                heapq.heappush(heap, (ng + abs(nx - goal[0]) + abs(ny - goal[1]), ng, (nx, ny)))
    return 6  # WAIT / unreachable


def _make_env(scenario: str, real_world: Optional[Path]):
    if real_world and RealMapPool is not None and (Path(real_world) / "maps").is_dir():
        pool = RealMapPool(real_world)
        return RealStardewMove2DEnv(pool, scenario=scenario, window_size=21, max_steps=160), True
    return StardewMove2DEnv(scenario=scenario, max_steps=80), False


def collect_dataset(out_dir: Path, episodes_per_scenario: int = 200, real_world: Optional[Path] = None) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_dir / "movedecision_trajectories.jsonl"
    stats = {s: {"episodes": 0, "success": 0, "steps": 0} for s in SCENARIOS}

    with jsonl_path.open("w", encoding="utf-8") as fp:
        for s_idx, scenario in enumerate(SCENARIOS):
            env, real = _make_env(scenario, real_world)
            for ep in range(episodes_per_scenario):
                obs, info = env.reset(seed=s_idx * 100000 + ep)
                transitions = []
                total_reward = 0.0
                done = False
                while not done:
                    # 专家在完整真实地图上规划；模型输入是 21x21 窗口
                    act = astar_next_action(
                        env.grid,
                        (env.player_pos[0], env.player_pos[1]),
                        (env.target_pos[0], env.target_pos[1]),
                        env.allow_destroy,
                    )
                    next_obs, reward, terminated, truncated, step_info = env.step(act)
                    transitions.append(
                        {
                            "action": int(act),
                            "action_name": ACTIONS[act],
                            "player_pos": list(env.player_pos),
                            "target_pos": list(env.target_pos),
                            "reward": round(float(reward), 3),
                            "collision": bool(step_info["collision"]),
                            "broke_obstacle": bool(step_info["broke_obstacle"]),
                        }
                    )
                    total_reward += reward
                    obs = next_obs
                    done = terminated or truncated

                record = {
                    "episode_id": f"{scenario}_{ep:05d}",
                    "scenario": scenario,
                    "submode": info.get("submode", "standard"),
                    "task_mode": info.get("task_mode", "clear_path_to_move"),
                    "map_name": getattr(env, "map_name", "sim"),
                    "map_size": [getattr(env, "width", 14), getattr(env, "height", 10)],
                    "allow_destroy": bool(env.allow_destroy),
                    "map_shape": list(obs["grid_2d"].shape) if isinstance(obs, dict) else [],
                    "status": "completed" if terminated else "failed",
                    "total_reward": round(float(total_reward), 2),
                    "steps": len(transitions),
                    "real_map": bool(real),
                    "transitions": transitions,
                }
                fp.write(json.dumps(record, ensure_ascii=False) + "\n")
                stats[scenario]["episodes"] += 1
                stats[scenario]["steps"] += len(transitions)
                if terminated:
                    stats[scenario]["success"] += 1

    manifest = {
        "dataset": "stardew_movedecision_2d",
        "source": "real_world" if real_world else "sim_env",
        "real_world": str(real_world) if real_world else "",
        "channels": 8,
        "window": 21,
        "stats": stats,
    }
    (out_dir / "dataset_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"采集完成：{jsonl_path} | 汇总：{json.dumps(stats, ensure_ascii=False)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[1] / "datasets" / "movedecision_real")
    parser.add_argument("--episodes-per-scenario", type=int, default=200)
    parser.add_argument("--real-world", type=Path, default=Path(__file__).resolve().parents[1] / "datasets" / "real_world")
    args = parser.parse_args()
    real = args.real_world if args.real_world.is_dir() else None
    collect_dataset(args.out, args.episodes_per_scenario, real)
