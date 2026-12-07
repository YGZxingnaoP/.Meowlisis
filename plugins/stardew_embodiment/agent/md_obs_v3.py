# -*- coding: utf-8 -*-
"""运行时与训练环境的观测适配层（单一实现来源）。

训练侧 `train/real_env_2d_v3.py` 是 11 通道 / 8 flags / 动作掩码的唯一权威实现；
运行时**复用同一份代码**，避免两套实现口径漂移（历史上就因为运行时自建 11 通道
缺 Ch4/Ch5/Ch7、把连接点当墙，导致真机原地徘徊）。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import numpy as np

_TRAIN_ENV = Path(__file__).resolve().parents[1] / "train" / "md" / "common" / "real_env_2d_v3.py"
_MOD_NAME = "stardew_md_env_v3_shared"


def _load_train_env():
    mod = sys.modules.get(_MOD_NAME)
    if mod is not None:
        return mod
    spec = importlib.util.spec_from_file_location(_MOD_NAME, _TRAIN_ENV)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载训练环境: {_TRAIN_ENV}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_MOD_NAME] = mod
    spec.loader.exec_module(mod)
    return mod


_ENV = _load_train_env()

RealMapV3 = _ENV.RealMapV3
RealMapV3Pool = _ENV.RealMapV3Pool
load_real_map = _ENV.load_real_map
build_11ch_map = _ENV.build_11ch_map
compute_action_mask_v3 = _ENV.compute_action_mask_v3
build_policy_flags_v3 = _ENV.build_policy_flags_v3
project_lookahead_waypoint = _ENV.project_lookahead_waypoint
astar_path = _ENV.astar_path
DIRS = _ENV.DIRS
WINDOW_SIZE = 21


def crop_window(full: np.ndarray, x: int, y: int, size: int = WINDOW_SIZE) -> np.ndarray:
    """与训练环境完全一致的 21×21 自我中心裁剪（越界补 0）。"""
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
        out[:, oy0:oy0 + (y1 - y0), ox0:ox0 + (x1 - x0)] = full[:, y0:y1, x0:x1]
    return out


def observe(map_obj: "RealMapV3", player: Tuple[int, int], goal: Tuple[int, int],
            waypoint: Optional[Tuple[int, int]], intended_portals, hazard_portals,
            visit_heatmap: Optional[np.ndarray] = None,
            allow_destroy: bool = False, max_break_cost: int = 0,
            tracking: bool = False) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """返回 (obs(11,21,21), flags(8,), action_mask(7,))，与训练环境同口径。"""
    map_obj.player_pos = (int(player[0]), int(player[1]))
    map_obj.goal = (int(goal[0]), int(goal[1]))
    map_obj.waypoint = tuple(int(v) for v in (waypoint or goal))
    full = build_11ch_map(map_obj, set(intended_portals or ()), visit_heatmap)
    obs = crop_window(full, int(player[0]), int(player[1]))
    flags = build_policy_flags_v3(
        player, map_obj.waypoint, goal, bool(allow_destroy), int(max_break_cost),
        bool(tracking), bool(intended_portals),
    )
    mask = compute_action_mask_v3(map_obj, int(player[0]), int(player[1]),
                                 bool(allow_destroy), int(max_break_cost), set(hazard_portals or ()))
    return obs, flags, mask
