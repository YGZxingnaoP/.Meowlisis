# -*- coding: utf-8 -*-
"""MoveDecision 真实地图 2D 环境：在 87 张真实 GameLocation 的碰撞/交互网格上训练。

保留 sim_env_2d 的 5 大场景、势能差分奖励、授权破障与动作掩码；只把“随机玩具地图”
替换为游戏内 WorldDump 导出的真实地图，并用 21×21 自我中心窗口作为模型输入。
"""
from __future__ import annotations

import random
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from sim_env_2d import ACTIONS, DIRS, StardewMove2DEnv
from complex_map_generator import extract_ego_window
from real_map_pool import RealMap, RealMapPool

try:
    import gymnasium as gym
    from gymnasium import spaces
except ImportError:
    gym = None
    spaces = None


class RealStardewMove2DEnv(StardewMove2DEnv):
    metadata = {"render_modes": ["ansi"]}

    def __init__(
        self,
        map_pool: RealMapPool,
        scenario: str = "static_path",
        window_size: int = 21,
        max_steps: int = 160,
        unauthorized_break_penalty: float = 8.0,
    ) -> None:
        super().__init__(
            width=1,
            height=1,
            scenario=scenario,
            max_steps=max_steps,
            unauthorized_break_penalty=unauthorized_break_penalty,
        )
        self.pool = map_pool
        self.window_size = window_size
        if spaces is not None:
            self.observation_space = spaces.Dict(
                {
                    "grid_2d": spaces.Box(0.0, 1.0, shape=(8, window_size, window_size), dtype=np.float32),
                    "policy_flags": spaces.Box(0.0, 1.0, shape=(4,), dtype=np.float32),
                }
            )
        self._place_scenario()

    def _place_scenario(self) -> None:
        mp: RealMap = self.pool.sample(self.rng)
        self.width, self.height = mp.width, mp.height
        self._base_channels = mp.channels.copy()
        self.grid = mp.channels.copy()
        self.map_name = mp.name
        cells = mp.passable_cells
        self.player_pos = list(self.rng.choice(cells))
        self.allow_destroy = self.scenario == "authorized_break"
        self.submode = "standard"
        self.task_mode = "clear_path_to_move"
        self.dynamic_triggered = False
        self.max_steps = max(200, min(800, int((self.width + self.height) * 2)))

        interactable = [
            (x, y)
            for y in range(self.height)
            for x in range(self.width)
            if self.grid[2, y, x] > 0.5 and (x, y) != tuple(self.player_pos)
        ]
        target_pool = [c for c in cells if c != tuple(self.player_pos)]
        if self.scenario == "entity_tracking":
            target_pool = [c for c in cells if c != tuple(self.player_pos)]
        elif interactable:
            target_pool = [c for c in interactable if c != tuple(self.player_pos)] or target_pool

        # 控制单局长度：目标离玩家太远会让 400+ 步轨迹主导训练，且真实游戏也很少这样赶路。
        px, py = self.player_pos
        max_dist = max(20, min(80, (self.width + self.height) // 3))
        nearby_pool = [
            c for c in target_pool
            if abs(c[0] - px) + abs(c[1] - py) <= max_dist
        ]
        if nearby_pool:
            target_pool = nearby_pool

        reachable = self._reachable_passable()
        reachable_pool = [c for c in target_pool if c in reachable]
        if reachable_pool:
            target_pool = reachable_pool
        else:
            target_pool = [c for c in reachable if c != tuple(self.player_pos)] or target_pool

        # 目标池已经过真实碰撞 BFS 过滤；只选一次，避免每局 40 次 A* 把训练采集拖死。
        self.grid = self._base_channels.copy()
        self.target_pos = list(self.rng.choice(target_pool))
        if self.scenario == "authorized_break":
            self._build_break_scenario()
        else:
            # 真实地图的“当前存档状态”只是无数种可能之一。训练必须在真实几何上
            # 随机增删障碍，且加完仍保证目标可达，否则模型会记住固定布局。
            self._randomize_obstacles()
        if self.scenario == "entity_tracking":
            self.grid[6, self.target_pos[1], self.target_pos[0]] = 1.0
        self._refresh_agent_layer()

    def _randomize_obstacles(self) -> None:
        """在真实可通行格上随机放置少量可破坏障碍；每次放置后 BFS 保证仍可达目标。"""
        target = (int(self.target_pos[0]), int(self.target_pos[1]))
        player = (int(self.player_pos[0]), int(self.player_pos[1]))
        candidates = [
            (x, y)
            for y in range(self.height)
            for x in range(self.width)
            if self.grid[1, y, x] < 0.5 and (x, y) not in (target, player)
        ]
        if not candidates:
            return
        self.rng.shuffle(candidates)
        wanted = self.rng.randint(1, max(1, min(10, len(candidates) // 40)))
        added = 0
        attempts = 0
        for x, y in candidates:
            if added >= wanted or attempts >= 40:
                break
            attempts += 1
            saved = self.grid[:, y, x].copy()
            self.grid[0, y, x] = 0.4
            self.grid[1, y, x] = 1.0
            self.grid[2, y, x] = 1.0
            self.grid[4, y, x] = 1.0
            self.grid[5, y, x] = 0.4
            if target not in self._reachable_passable():
                self.grid[:, y, x] = saved
            else:
                added += 1

    def _reachable_passable(self) -> set:
        """真实碰撞网格上的四方向 BFS，得到玩家当前能走到的格子。"""
        from collections import deque

        start = (int(self.player_pos[0]), int(self.player_pos[1]))
        seen = {start}
        q = deque([start])
        while q:
            x, y = q.popleft()
            for dx, dy in DIRS.values():
                nx, ny = x + dx, y + dy
                if not (0 <= nx < self.width and 0 <= ny < self.height):
                    continue
                if (nx, ny) in seen or self.grid[1, ny, nx] > 0.5:
                    continue
                seen.add((nx, ny))
                q.append((nx, ny))
        return seen

    def _build_break_scenario(self) -> None:
        """在真实地图上围住目标：50% 全封死（必须破障），50% 留一个缺口（应绕路）。"""
        tx, ty = self.target_pos
        if tx <= 0 or ty <= 0 or tx >= self.width - 1 or ty >= self.height - 1:
            self.submode = "standard"
            return
        prefer_detour = self.rng.random() < 0.5
        self.submode = "prefer_detour" if prefer_detour else "must_break"
        neighbors = [(tx, ty - 1), (tx + 1, ty), (tx, ty + 1), (tx - 1, ty)]
        gap = self.rng.randrange(4) if prefer_detour else -1
        for idx, (nx, ny) in enumerate(neighbors):
            if idx == gap:
                continue
            if (nx, ny) == tuple(self.player_pos):
                continue
            self.grid[0, ny, nx] = 0.4
            self.grid[1, ny, nx] = 1.0
            self.grid[2, ny, nx] = 1.0
            self.grid[4, ny, nx] = 1.0
            self.grid[5, ny, nx] = 0.4
        self.task_mode = "clear_path_to_move"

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
        self._place_scenario()
        return self._obs(), {
            "scenario": self.scenario,
            "submode": self.submode,
            "task_mode": self.task_mode,
            "allow_destroy": self.allow_destroy,
            "map": self.map_name,
            "map_size": [self.width, self.height],
        }

    def _obs(self) -> Dict[str, np.ndarray]:
        ego = extract_ego_window(
            self.grid,
            (int(self.player_pos[0]), int(self.player_pos[1])),
            (int(self.target_pos[0]), int(self.target_pos[1])),
            window_size=self.window_size,
        )
        flags = np.array(
            [
                1.0 if self.allow_destroy else 0.0,
                1.0 if self.scenario == "entity_tracking" else 0.0,
                self.player_pos[0] / max(1, self.width - 1),
                self.player_pos[1] / max(1, self.height - 1),
            ],
            dtype=np.float32,
        )
        return {"grid_2d": np.asarray(ego, dtype=np.float32), "policy_flags": flags}
