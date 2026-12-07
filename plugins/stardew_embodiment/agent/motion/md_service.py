# -*- coding: utf-8 -*-
"""MoveDecision v3 运行时：复用训练环境的 11 通道/8 flags/硬掩码，ONNX 逐格推理 + A* 兜底。

训练侧实现见 `train/real_env_2d_v3.py`；本模块通过 `agent/md_obs_v3.py` **直接复用同一份实现**，
不再自建通道，避免口径漂移（历史 bug：运行时缺 Ch4/Ch5/Ch7、把连接点当墙 → 真机原地徘徊）。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np

from .. import md_obs_v3
from ..world_data import WorldData

ACTION_UP, ACTION_RIGHT, ACTION_DOWN, ACTION_LEFT = 0, 1, 2, 3
ACTION_BREAK, ACTION_INTERACT, ACTION_WAIT = 4, 5, 6
ACTION_NAMES = {0: "up", 1: "right", 2: "down", 3: "left", 4: "break", 5: "interact", 6: "wait"}
DIR_VEC = {0: (0, -1), 1: (1, 0), 2: (0, 1), 3: (-1, 0)}
WINDOW = md_obs_v3.WINDOW_SIZE


class MoveDecisionV3Service:
    """11 通道 ONNX 策略；缺失时 available=False（执行器自动退回 Mod A*）。"""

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

    def load_map(self, payload: Dict[str, Any], name: str = "") -> Optional[Any]:
        """用训练环境同一个 loader 构建 RealMapV3（含 portal/关门/可破坏/动态实体语义）。"""
        try:
            map_obj = md_obs_v3.load_real_map(payload, name or None)
            # 保留原始导出，供工具选择（石头/树/杂草）使用
            setattr(map_obj, "source_payload", payload)
            return map_obj
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def tool_for_tile(map_obj: Any, x: int, y: int) -> str:
        """按真实对象选工具：石头/矿→镐，树/树桩/树枝/灌木→斧，杂草/草→镰刀，耕地→锄头。

        必须覆盖三个来源：objects、terrain_features、large_terrain_features（大树/大灌木多边形），
        否则大灌木会掉到默认值被当成石头（历史上就出现过"拿镐子砍树"）。
        """
        payload = getattr(map_obj, "source_payload", {}) or {}
        loc = payload.get("location") if isinstance(payload.get("location"), dict) else payload
        x, y = int(x), int(y)

        AXE_KEYS = ("tree", "stump", "log", "twig", "seed", "sapling", "bush", "wood",
                    "树", "桩", "枝", "苗", "灌木")
        SCYTHE_KEYS = ("weed", "grass", "flower", "fiber", "杂草", "野草", "草", "花", "纤维")
        PICK_KEYS = ("stone", "ore", "coal", "geode", "clump", "rock", "crystal", "boulder",
                     "石", "矿", "煤", "结晶", "圆石")

        def classify(name: str) -> Optional[str]:
            n = (name or "").lower()
            if not n:
                return None
            if any(k in n for k in AXE_KEYS):
                return "axe"
            if any(k in n for k in SCYTHE_KEYS):
                return "scythe"
            if any(k in n for k in PICK_KEYS):
                return "pickaxe"
            return None

        # 1) 普通 object
        for obj in (loc.get("objects") or []):
            try:
                if int(obj.get("x")) == x and int(obj.get("y")) == y:
                    got = classify(str(obj.get("name") or ""))
                    if got:
                        return got
                    break
            except (TypeError, ValueError):
                continue
        # 2) terrain_features（Tree/Grass/Bush/HoeDirt）
        for tf in (loc.get("terrain_features") or []):
            try:
                if int(tf.get("x")) == x and int(tf.get("y")) == y:
                    got = classify(str(tf.get("type") or ""))
                    if got:
                        return got
                    break
            except (TypeError, ValueError):
                continue
        # 3) large_terrain_features（矩形大树/大灌木）
        for lf in (loc.get("large_terrain_features") or []):
            try:
                left = int(lf.get("left", lf.get("x", 0)))
                top = int(lf.get("top", lf.get("y", 0)))
                right = int(lf.get("right", left))
                bottom = int(lf.get("bottom", top))
            except (TypeError, ValueError):
                continue
            if left <= x <= right and top <= y <= bottom:
                got = classify(str(lf.get("type") or ""))
                if got:
                    return got
        # 4) 资源簇（矿石）
        for rc in (loc.get("resource_clumps") or []):
            try:
                if int(rc.get("x")) == x and int(rc.get("y")) == y:
                    return "pickaxe"
            except (TypeError, ValueError):
                continue
        return "pickaxe"

    def plan_astar(self, map_obj: Any, start: Tuple[int, int], goal: Tuple[int, int],
                   allow_destroy: bool = False, max_break_cost: int = 0,
                   forbid: Iterable[Tuple[int, int]] = ()) -> Optional[List[Tuple[int, int]]]:
        try:
            return md_obs_v3.astar_path(
                map_obj, tuple(int(v) for v in start), tuple(int(v) for v in goal),
                allow_destroy=bool(allow_destroy), max_break_cost=int(max_break_cost),
                hazard_portals=set(tuple(int(v) for v in p) for p in forbid),
            )
        except Exception:  # noqa: BLE001
            return None

    def select(self, map_obj: Any, player: Tuple[int, int], goal: Tuple[int, int],
               waypoint: Optional[Tuple[int, int]] = None, intended_portals: Iterable[Tuple[int, int]] = (),
               hazard_portals: Iterable[Tuple[int, int]] = (), visit_heatmap: Optional[np.ndarray] = None,
               allow_destroy: bool = False, max_break_cost: int = 0,
               tracking: bool = False) -> Tuple[int, float, np.ndarray]:
        """返回 (action, logit_margin, mask)；无模型返回 (-1, 0, mask)。"""
        obs, flags, mask = md_obs_v3.observe(
            map_obj, player, goal, waypoint, intended_portals, hazard_portals,
            visit_heatmap=visit_heatmap, allow_destroy=allow_destroy,
            max_break_cost=max_break_cost, tracking=tracking,
        )
        if not self.available:
            return -1, 0.0, mask
        feed = {self.input_names[0]: obs[None, ...].astype(np.float32)}
        if len(self.input_names) > 1:
            feed[self.input_names[1]] = flags[None, :].astype(np.float32)
        logits = self.session.run(None, feed)[0][0]
        masked = np.where(mask > 0.5, logits, -1e9)
        order = np.sort(masked)
        margin = float(order[-1] - order[-2]) if order.size > 1 else 0.0
        return int(np.argmax(masked)), margin, mask
