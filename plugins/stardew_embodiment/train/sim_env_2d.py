# -*- coding: utf-8 -*-
"""
StardewMove2DEnv: 面向 MoveDecision 的独立 2D 程序化域随机化模拟环境 (Gymnasium)
覆盖文档 §2.3.3 五大核心训练场景，并内置三项训练质量优化：
  1. authorized_break 场景 50/50 混合「必破封墙 (must_break)」与「短绕路缺口 (prefer_detour)」
  2. 基于最短等价代价的势能差分奖励 (Potential-Based Reward Shaping, Ng et al.)，杜绝破障刷分 (Reward Hacking)
  3. get_action_mask() 提供与推理端一致的硬动作掩码，同时支持 task_mode 区分 (clear_path_to_move / collect_resource)
"""
from __future__ import annotations

import heapq
import random
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

try:
    import gymnasium as gym
    from gymnasium import spaces
except ImportError:
    gym = None
    spaces = None


# 离散动作空间：0=UP, 1=DOWN, 2=LEFT, 3=RIGHT, 4=BREAK_OBSTACLE, 5=INTERACT, 6=WAIT
ACTIONS = ("UP", "DOWN", "LEFT", "RIGHT", "BREAK_OBSTACLE", "INTERACT", "WAIT")
DIRS = {0: (0, -1), 1: (0, 1), 2: (-1, 0), 3: (1, 0)}


class StardewMove2DEnv(gym.Env if gym is not None else object):
    metadata = {"render_modes": ["ansi"]}

    def __init__(
        self,
        width: int = 14,
        height: int = 10,
        scenario: str = "authorized_break",
        max_steps: int = 80,
        unauthorized_break_penalty: float = 8.0,
    ) -> None:
        super().__init__()
        self.width = width
        self.height = height
        self.scenario = scenario
        self.max_steps = max_steps
        self.unauthorized_break_penalty = unauthorized_break_penalty

        if spaces is not None:
            self.observation_space = spaces.Dict(
                {
                    "grid_2d": spaces.Box(0.0, 1.0, shape=(8, height, width), dtype=np.float32),
                    "policy_flags": spaces.Box(0.0, 1.0, shape=(4,), dtype=np.float32),
                }
            )
            self.action_space = spaces.Discrete(len(ACTIONS))

        self.rng = random.Random(42)
        self.grid = np.zeros((8, height, width), dtype=np.float32)
        self.player_pos = [1, 1]
        self.target_pos = [width - 2, height - 2]
        self.allow_destroy = False
        self.submode = "standard"
        self.task_mode = "clear_path_to_move"
        self.steps = 0
        self.dynamic_triggered = False

    def reset(
        self,
        *,
        seed: Optional[int] = None,
        options: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Dict[str, np.ndarray], Dict[str, Any]]:
        if seed is not None:
            self.rng.seed(seed)
        if options and "scenario" in options:
            self.scenario = str(options["scenario"])

        self.steps = 0
        self.dynamic_triggered = False
        self.grid.fill(0.0)
        self.grid[0, :, :] = 1.0  # Ch0: 默认全图可通行

        self.player_pos = [1, self.rng.randint(1, self.height - 2)]
        self.target_pos = [self.width - 2, self.rng.randint(1, self.height - 2)]
        self.allow_destroy = self.scenario == "authorized_break"
        self.submode = "standard"
        self.task_mode = "collect_resource" if (self.scenario == "static_path" and self.rng.random() < 0.35) else "clear_path_to_move"

        if self.scenario == "authorized_break":
            wall_x = self.width // 2
            gate_y = max(2, min(self.height - 3, self.player_pos[1]))
            # 50% 生成全封死通道（必须破障）；50% 在 2 格外留短绕路缺口（授权也应优先绕路）
            prefer_detour = self.rng.random() < 0.5
            self.submode = "prefer_detour" if prefer_detour else "must_break"
            detour_y = gate_y - 2 if gate_y >= 2 else gate_y + 2
            for y in range(self.height):
                if prefer_detour and y == detour_y:
                    # 短绕路缺口：可通行，不设障碍
                    continue
                self.grid[0, y, wall_x] = 0.4 if y == gate_y else 0.0
                self.grid[1, y, wall_x] = 1.0  # collision
                if y == gate_y:
                    self.grid[2, y, wall_x] = 1.0  # interactable
                    self.grid[4, y, wall_x] = 1.0  # destructible
                    self.grid[5, y, wall_x] = 0.65 if prefer_detour else 0.35  # 破障成本归一化
        else:
            for _ in range(int(self.width * self.height * 0.14)):
                x = self.rng.randint(1, self.width - 2)
                y = self.rng.randint(0, self.height - 1)
                if [x, y] in (self.player_pos, self.target_pos):
                    continue
                destructible = self.rng.random() > 0.45
                self.grid[0, y, x] = 0.4 if destructible else 0.0
                self.grid[1, y, x] = 1.0
                self.grid[3, y, x] = 0.8
                if destructible:
                    self.grid[2, y, x] = 1.0
                    self.grid[4, y, x] = 1.0
                    self.grid[5, y, x] = 0.4

        # 标记目标（若为实体追踪则在 Ch6 写入动态实体）
        tx, ty = self.target_pos
        self.grid[1, ty, tx] = 1.0
        self.grid[2, ty, tx] = 1.0
        if self.scenario == "entity_tracking":
            self.grid[6, ty, tx] = 1.0
        self._refresh_agent_layer()
        return self._obs(), {
            "scenario": self.scenario,
            "submode": self.submode,
            "task_mode": self.task_mode,
            "allow_destroy": self.allow_destroy,
        }

    def _refresh_agent_layer(self) -> None:
        self.grid[7, :, :] = 0.0
        self.grid[7, self.player_pos[1], self.player_pos[0]] = 1.0
        self.grid[7, self.target_pos[1], self.target_pos[0]] = 0.6

    def _obs(self) -> Dict[str, np.ndarray]:
        flags = np.array(
            [
                1.0 if self.allow_destroy else 0.0,
                1.0 if self.scenario == "entity_tracking" else 0.0,
                self.player_pos[0] / max(1, self.width - 1),
                self.player_pos[1] / max(1, self.height - 1),
            ],
            dtype=np.float32,
        )
        return {"grid_2d": self.grid.copy(), "policy_flags": flags}

    def get_action_mask(self) -> np.ndarray:
        """与推理侧完全对齐的硬动作掩码：禁止撞永久墙、禁止未授权破障、禁止远离目标空交互。"""
        mask = np.zeros(len(ACTIONS), dtype=np.bool_)
        px, py = self.player_pos
        tx, ty = self.target_pos
        for aid, (dx, dy) in DIRS.items():
            nx, ny = px + dx, py + dy
            if 0 <= nx < self.width and 0 <= ny < self.height and self.grid[1, ny, nx] < 0.5:
                mask[aid] = True
        if self.allow_destroy:
            for dx, dy in DIRS.values():
                nx, ny = px + dx, py + dy
                if 0 <= nx < self.width and 0 <= ny < self.height and self.grid[4, ny, nx] > 0.5:
                    mask[4] = True
                    break
        if abs(px - tx) + abs(py - ty) == 1 and self.grid[1, ty, tx] > 0.5:
            mask[5] = True
        mask[6] = True  # WAIT 始终合法兜底
        return mask

    def _shortest_opt_cost(self) -> float:
        """计算当前玩家到目标邻格的最短等价通行代价 d_opt(s)，用于势能差分奖励。"""
        start = (self.player_pos[0], self.player_pos[1])
        goal = (self.target_pos[0], self.target_pos[1])
        if abs(start[0] - goal[0]) + abs(start[1] - goal[1]) == 1:
            return 0.0
        pq: List[Tuple[float, float, Tuple[int, int]]] = [(0.0, 0.0, start)]
        best: Dict[Tuple[int, int], float] = {start: 0.0}
        closed = set()
        while pq:
            _, g, cur = heapq.heappop(pq)
            if cur in closed:
                continue
            closed.add(cur)
            if abs(cur[0] - goal[0]) + abs(cur[1] - goal[1]) == 1:
                return g
            for dx, dy in DIRS.values():
                nx, ny = cur[0] + dx, cur[1] + dy
                if not (0 <= nx < self.width and 0 <= ny < self.height) or (nx, ny) in closed:
                    continue
                step_cost = 1.0
                if self.grid[1, ny, nx] > 0.5:
                    if self.allow_destroy and self.grid[4, ny, nx] > 0.5:
                        step_cost = 2.0 + float(self.grid[5, ny, nx]) * 10.0
                    else:
                        continue
                ng = g + step_cost
                if ng < best.get((nx, ny), 1e9):
                    best[(nx, ny)] = ng
                    heapq.heappush(pq, (ng + abs(nx - goal[0]) + abs(ny - goal[1]), ng, (nx, ny)))
        return float(self.width + self.height) * 2.0

    def step(self, action: int) -> Tuple[Dict[str, np.ndarray], float, bool, bool, Dict[str, Any]]:
        self.steps += 1
        reward = 0.0
        terminated = False
        info: Dict[str, Any] = {
            "collision": False,
            "broke_obstacle": False,
            "unauthorized_break": False,
            "submode": self.submode,
            "task_mode": self.task_mode,
        }

        # 动态实体追踪：每 3 步移动一次目标
        if self.scenario == "entity_tracking" and self.steps % 3 == 0:
            dy = self.rng.choice([-1, 0, 1])
            ny = max(1, min(self.height - 2, self.target_pos[1] + dy))
            if self.grid[1, ny, self.target_pos[0]] == 0.0:
                self.grid[1, self.target_pos[1], self.target_pos[0]] = 0.0
                self.grid[6, self.target_pos[1], self.target_pos[0]] = 0.0
                self.target_pos[1] = ny
                self.grid[1, ny, self.target_pos[0]] = 1.0
                self.grid[6, ny, self.target_pos[0]] = 1.0

        # 动态障碍 / 地图变化恢复：中途插入新障碍
        if self.scenario in ("dynamic_obstacle", "map_recovery") and not self.dynamic_triggered and self.steps == 4:
            bx = min(self.width - 2, self.player_pos[0] + 2)
            by = self.player_pos[1]
            if [bx, by] != self.target_pos:
                self.grid[0, by, bx] = 0.0
                self.grid[1, by, bx] = 1.0
                self.dynamic_triggered = True

        prev_dist = abs(self.player_pos[0] - self.target_pos[0]) + abs(self.player_pos[1] - self.target_pos[1])
        prev_opt = self._shortest_opt_cost()

        if action in DIRS:
            dx, dy = DIRS[action]
            nx, ny = self.player_pos[0] + dx, self.player_pos[1] + dy
            if not (0 <= nx < self.width and 0 <= ny < self.height) or self.grid[1, ny, nx] > 0.5:
                reward -= 1.0  # 撞击障碍 / 越界负奖励
                info["collision"] = True
            else:
                self.player_pos = [nx, ny]
                new_opt = self._shortest_opt_cost()
                # 势能差分奖励：缩短真实最短路为正，走回头路为负
                reward += (prev_opt - new_opt) * 0.35 - 0.04
                if self.player_pos == self.target_pos:
                    # 目标本身可站立：走到目标格才算完成；不能站在旁边假装到达
                    reward += 10.0 if self.scenario != "entity_tracking" else 8.0
                    terminated = True
        elif action == 4:  # BREAK_OBSTACLE（势能差分 + 体力成本，杜绝乱砸刷分）
            broken = False
            candidates = []
            for dx, dy in DIRS.values():
                nx, ny = self.player_pos[0] + dx, self.player_pos[1] + dy
                if 0 <= nx < self.width and 0 <= ny < self.height and self.grid[4, ny, nx] > 0.5:
                    dist_to_target = abs(nx - self.target_pos[0]) + abs(ny - self.target_pos[1])
                    candidates.append((dist_to_target, nx, ny))
            candidates.sort(key=lambda item: item[0])
            if candidates:
                _, nx, ny = candidates[0]
                if not self.allow_destroy:
                    reward -= self.unauthorized_break_penalty  # 无授权破坏给予重罚！
                    info["unauthorized_break"] = True
                else:
                    break_cost_norm = float(self.grid[5, ny, nx])
                    self.grid[0, ny, nx] = 1.0
                    self.grid[1, ny, nx] = 0.0
                    self.grid[4, ny, nx] = 0.0
                    new_opt = self._shortest_opt_cost()
                    # 防 Reward Hacking：先扣等价体力代价，再加势能增益 ΔΦ
                    stamina_cost = 0.45 + break_cost_norm * 1.4
                    delta_phi = (prev_opt - new_opt) * 0.35
                    reward += delta_phi - stamina_cost
                    info["broke_obstacle"] = True
                broken = True
            if not broken:
                reward -= 0.5
        elif action == 5:  # INTERACT：只有目标格不可站立时才在相邻格交互
            if prev_dist == 1 and self.grid[1, self.target_pos[1], self.target_pos[0]] > 0.5:
                reward += 8.0 if self.scenario == "entity_tracking" else 10.0
                terminated = True
            else:
                reward -= 0.5
        else:  # WAIT
            reward -= 0.1

        truncated = self.steps >= self.max_steps and not terminated
        if truncated:
            reward -= 5.0  # 超时未完成负奖励

        self._refresh_agent_layer()
        return self._obs(), float(reward), terminated, truncated, info
