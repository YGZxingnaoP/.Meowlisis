# -*- coding: utf-8 -*-
"""
MoveDecision 2D 轨迹数据采集脚本 (对齐文档 §2.3.3)
使用 A* + 授权破障求解器在 5 大域随机化场景中批量生成完整行动轨迹：
- 初始地图 (8, H, W)
- 初始玩家位置与目标位置
- 每一步动作、碰撞标记、是否使用破障、奖励与最终结果
"""
from __future__ import annotations

import argparse
import heapq
import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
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
    if abs(start[0] - goal[0]) + abs(start[1] - goal[1]) == 1:
        return 5  # INTERACT

    heap: List[Tuple[float, float, Tuple[int, int]]] = [(0.0, 0.0, start)]
    came: Dict[Tuple[int, int], Tuple[int, int]] = {}
    g_map: Dict[Tuple[int, int], float] = {start: 0.0}
    closed = set()

    while heap:
        _, g, curr = heapq.heappop(heap)
        if curr in closed:
            continue
        closed.add(curr)
        if abs(curr[0] - goal[0]) + abs(curr[1] - goal[1]) == 1:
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
                    # 绕路 vs 破障等价步数平衡：break_cost 折算等价绕路步数
                    cost = 2.0 + float(grid[5, ny, nx]) * 10.0
                else:
                    continue
            ng = g + cost
            if ng < g_map.get((nx, ny), float("inf")):
                g_map[(nx, ny)] = ng
                came[(nx, ny)] = curr
                heapq.heappush(heap, (ng + abs(nx - goal[0]) + abs(ny - goal[1]), ng, (nx, ny)))
    return 6  # WAIT / unreachable


def collect_dataset(out_dir: Path, episodes_per_scenario: int = 200) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = out_dir / "movedecision_trajectories.jsonl"
    stats = {s: {"episodes": 0, "success": 0, "steps": 0} for s in SCENARIOS}

    with jsonl_path.open("w", encoding="utf-8") as fp:
        for s_idx, scenario in enumerate(SCENARIOS):
            env = StardewMove2DEnv(scenario=scenario)
            for ep in range(episodes_per_scenario):
                obs, info = env.reset(seed=s_idx * 100000 + ep)
                transitions = []
                total_reward = 0.0
                done = False
                while not done:
                    act = astar_next_action(
                        obs["grid_2d"],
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
                    "allow_destroy": bool(env.allow_destroy),
                    "map_shape": [8, env.height, env.width],
                    "status": "completed" if terminated else "failed",
                    "total_reward": round(float(total_reward), 2),
                    "steps": len(transitions),
                    "transitions": transitions,
                }
                fp.write(json.dumps(record, ensure_ascii=False) + "\n")
                stats[scenario]["episodes"] += 1
                stats[scenario]["steps"] += len(transitions)
                if terminated:
                    stats[scenario]["success"] += 1

    manifest = {
        "dataset": "stardew_movedecision_2d",
        "target_scale_note": "文档目标：5 场景各 10,000 + 综合测试 5,000（当前按 --episodes-per-scenario 控制）",
        "channels": 8,
        "map_size": [14, 10],
        "stats": stats,
    }
    (out_dir / "dataset_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"采集完成：{jsonl_path} | 汇总：{json.dumps(stats, ensure_ascii=False)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=Path("datasets/movedecision_2d"))
    parser.add_argument("--episodes-per-scenario", type=int, default=200)
    args = parser.parse_args()
    collect_dataset(args.out, args.episodes_per_scenario)
