# -*- coding: utf-8 -*-
"""
MoveDecision Service (Model 2: A* + 2D BC/PPO 混合控制器)
严格职责边界：
- 接收主 LLM 下发的 MoveDecisionTask（明确目标、授权交互输入、是否允许破障开路）。
- 传统确定性 A* 为基础寻路基线；支持动态地图变更重规划与移动实体追踪。
- 未获 allow_destroy_obstacles=True 授权时，严禁破坏任何障碍物！
- 仅执行主 LLM 授权的基础输入（左键/右键），不自行决策战斗/进食/高层目标。
"""
from __future__ import annotations

import heapq
from typing import Dict, List, Optional, Tuple

from .map_manager import EntityManager, MapManager
from .schemas import MoveDecisionResult, MoveDecisionTask


class MoveDecisionService:
    def __init__(
        self,
        map_mgr: MapManager,
        ent_mgr: EntityManager,
        onnx_model_path: Optional[str] = None,
    ) -> None:
        self.map_mgr = map_mgr
        self.ent_mgr = ent_mgr
        self.onnx_session = None
        if onnx_model_path:
            self._try_load_onnx(onnx_model_path)

    def _try_load_onnx(self, path: str) -> None:
        try:
            import onnxruntime as ort  # type: ignore
            self.onnx_session = ort.InferenceSession(path, providers=["CPUExecutionProvider"])
        except Exception:
            self.onnx_session = None

    def plan_astar(
        self,
        start: Tuple[int, int],
        goal: Tuple[int, int],
        need_adjacent: bool,
        allow_destroy: bool,
        max_break_cost: int = 3,
    ) -> Optional[List[Tuple[int, int]]]:
        def reached(x: int, y: int) -> bool:
            dist = abs(x - goal[0]) + abs(y - goal[1])
            return dist == 1 if need_adjacent else dist == 0

        open_heap: List[Tuple[float, float, Tuple[int, int]]] = [
            (abs(start[0] - goal[0]) + abs(start[1] - goal[1]), 0.0, start)
        ]
        came_from: Dict[Tuple[int, int], Tuple[int, int]] = {}
        g_score: Dict[Tuple[int, int], float] = {start: 0.0}
        closed = set()

        while open_heap:
            _, g, curr = heapq.heappop(open_heap)
            if curr in closed:
                continue
            closed.add(curr)
            if reached(curr[0], curr[1]):
                path = [curr]
                while curr in came_from:
                    curr = came_from[curr]
                    path.append(curr)
                path.reverse()
                return path

            for dx, dy in ((0, -1), (0, 1), (-1, 0), (1, 0)):
                nx, ny = curr[0] + dx, curr[1] + dy
                if not self.map_mgr.in_bounds(nx, ny) or (nx, ny) in closed:
                    continue
                if self.is_soft_blocked((nx, ny)):
                    continue
                cell = self.map_mgr.tiles[ny][nx]
                step_cost = 1.0
                if cell.collision:
                    if allow_destroy and cell.destructible and cell.break_cost <= max_break_cost:
                        # 绕路 vs 破障等价步数成本 C_eq = 2.0 + break_cost * 2.5
                        step_cost = 2.0 + cell.break_cost * 2.5
                    else:
                        continue
                ng = g + step_cost
                if ng < g_score.get((nx, ny), float("inf")):
                    g_score[(nx, ny)] = ng
                    came_from[(nx, ny)] = curr
                    h = abs(nx - goal[0]) + abs(ny - goal[1])
                    heapq.heappush(open_heap, (ng + h, ng, (nx, ny)))
        return None

    # ---------- 连续失败熔断器（Circuit Breaker · 60s TTL 软障碍） ----------
    def _ensure_breaker_state(self) -> None:
        if not hasattr(self, "_fail_counts"):
            self._fail_counts: Dict[str, int] = {}
            self._soft_blocked: Dict[Tuple[int, int], float] = {}

    def is_soft_blocked(self, pos: Tuple[int, int]) -> bool:
        import time
        self._ensure_breaker_state()
        exp = self._soft_blocked.get(pos)
        if exp is None:
            return False
        if time.time() > exp:
            self._soft_blocked.pop(pos, None)
            return False
        return True

    def record_blocked_failure(self, target_id: str, pos: Tuple[int, int], ttl_sec: float = 60.0) -> bool:
        """同一目标连续 2 次 blocked 触发熔断，将异常格标为临时软障碍，防止主 LLM 反复重试烧 Token。"""
        import time
        self._ensure_breaker_state()
        self._fail_counts[target_id] = self._fail_counts.get(target_id, 0) + 1
        if self._fail_counts[target_id] >= 2:
            self._soft_blocked[pos] = time.time() + ttl_sec
            return True
        return False

    # ---------- ONNX 推理侧合法动作硬掩码（Action Masking · 保证 0 撞墙 / 0 违规破障） ----------
    def compute_action_mask(
        self,
        pos: Tuple[int, int],
        target_pos: Tuple[int, int],
        allow_destroy: bool,
        max_break_cost: int = 3,
    ) -> List[float]:
        """返回 7 维掩码 [UP, DOWN, LEFT, RIGHT, BREAK, INTERACT, WAIT]：1.0=合法, 0.0=禁止。"""
        dirs = ((0, -1), (0, 1), (-1, 0), (1, 0))
        mask = [0.0] * 7
        can_break_any = False
        for idx, (dx, dy) in enumerate(dirs):
            nx, ny = pos[0] + dx, pos[1] + dy
            if not self.map_mgr.in_bounds(nx, ny):
                continue
            cell = self.map_mgr.tiles[ny][nx]
            if not cell.collision and not self.is_soft_blocked((nx, ny)):
                mask[idx] = 1.0
            elif allow_destroy and cell.destructible and cell.break_cost <= max_break_cost:
                can_break_any = True
        mask[4] = 1.0 if can_break_any else 0.0
        mask[5] = 1.0 if (abs(pos[0] - target_pos[0]) + abs(pos[1] - target_pos[1]) == 1) else 0.0
        mask[6] = 1.0  # WAIT 始终允许兜底
        return mask

    def select_action_with_onnx(
        self,
        grid_2d: Any,
        policy_flags: Any,
        target_pos: Tuple[int, int],
        allow_destroy: bool,
        max_break_cost: int = 3,
    ) -> Optional[int]:
        """当加载了 ONNX 2D 策略模型时，叠加硬 Action Masking 推理最优合法动作。"""
        if self.onnx_session is None:
            return None
        import numpy as np  # type: ignore
        logits, _ = self.onnx_session.run(
            None,
            {
                "grid_2d": np.asarray(grid_2d, dtype=np.float32)[None, ...],
                "policy_flags": np.asarray(policy_flags, dtype=np.float32)[None, ...],
            },
        )
        mask = np.asarray(
            self.compute_action_mask(self.map_mgr.player_pos, target_pos, allow_destroy, max_break_cost),
            dtype=np.float32,
        )
        masked_logits = logits[0] + (1.0 - mask) * (-1e9)
        return int(np.argmax(masked_logits))

    def execute_task_sync(self, task: MoveDecisionTask, on_progress: Optional[Any] = None) -> MoveDecisionResult:
        """同步执行/验证一个 MoveDecisionTask；支持 on_progress 双阶段刷新活动进度而不覆盖主 LLM 想法。"""
        target_pos = tuple(task.target["position"])
        target_id = str(task.target.get("id", ""))
        allow_destroy = bool(task.path_policy.get("allow_destroy_obstacles", False))
        max_break_cost = int(task.path_policy.get("max_break_cost", 3))

        if task.target.get("type") == "entity" and target_id in self.ent_mgr.entities:
            target_pos = self.ent_mgr.entities[target_id].position

        goal_cell = self.map_mgr.tiles[target_pos[1]][target_pos[0]]
        need_adjacent = goal_cell.collision
        path = self.plan_astar(
            start=self.map_mgr.player_pos,
            goal=(target_pos[0], target_pos[1]),
            need_adjacent=need_adjacent,
            allow_destroy=allow_destroy,
            max_break_cost=max_break_cost,
        )
        if not path:
            return MoveDecisionResult(
                task_id=task.task_id,
                status="failed",
                position=self.map_mgr.player_pos,
                interaction_result="failed",
                target_reached=False,
                failure_reason="unreachable",
            )

        obstacles_broken: List[str] = []
        total_steps = max(1, len(path) - 1)
        for idx, (nx, ny) in enumerate(path[1:], start=1):
            cell = self.map_mgr.tiles[ny][nx]
            if cell.collision:
                if not allow_destroy or not cell.destructible:
                    self.record_blocked_failure(target_id, (nx, ny))
                    return MoveDecisionResult(
                        task_id=task.task_id,
                        status="failed",
                        position=self.map_mgr.player_pos,
                        interaction_result="failed",
                        target_reached=False,
                        failure_reason="blocked",
                    )
                for oid in list(cell.object_ids):
                    self.map_mgr.remove_object(oid)
                    obstacles_broken.append(oid)
            self.map_mgr.player_pos = (nx, ny)
            if callable(on_progress):
                on_progress(f"移动至 {target_id} ({idx}/{total_steps} 步)")

        self._ensure_breaker_state()
        self._fail_counts.pop(target_id, None)
        authorized_input = bool(task.interaction.get("authorized", False))
        return MoveDecisionResult(
            task_id=task.task_id,
            status="completed",
            position=self.map_mgr.player_pos,
            interaction_result="success" if authorized_input else "skipped",
            target_reached=True,
            steps_taken=max(0, len(path) - 1),
            obstacles_broken=obstacles_broken,
        )
