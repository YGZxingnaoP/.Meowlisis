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

import asyncio
import heapq
import time
from typing import Any, Dict, List, Optional, Tuple

from .map_manager import EntityManager, MapManager
from .schemas import MoveDecisionResult, MoveDecisionTask


class MoveDecisionService:
    def __init__(
        self,
        map_mgr: MapManager,
        ent_mgr: EntityManager,
        onnx_model_path: Optional[str] = None,
        mode: str = "astar",
    ) -> None:
        self.map_mgr = map_mgr
        self.ent_mgr = ent_mgr
        self.mode = str(mode or "astar")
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
        adjacent = abs(pos[0] - target_pos[0]) + abs(pos[1] - target_pos[1]) == 1
        target_cell = self.map_mgr.tiles[target_pos[1]][target_pos[0]]
        # 只有目标格本身不可站立（物体/NPC/建筑）才需要“在旁边交互”；
        # 空地目标必须走上去，不能站在旁边就假装到达。
        mask[5] = 1.0 if (adjacent and target_cell.collision) else 0.0
        mask[6] = 1.0  # WAIT 始终允许兜底
        return mask

    @staticmethod
    def _ego_window(grid_2d: Any, player_pos: Tuple[int, int], target_pos: Tuple[int, int], window_size: int = 21) -> Any:
        """把任意真实地图裁成训练时同款 21×21 自我中心窗口。"""
        import numpy as np

        arr = np.asarray(grid_2d, dtype=np.float32)
        _, h, w = arr.shape
        if h == window_size and w == window_size:
            return arr
        half = window_size // 2
        px, py = player_pos
        tx, ty = target_pos
        out = np.zeros((8, window_size, window_size), dtype=np.float32)
        for wy in range(window_size):
            gy = py - half + wy
            for wx in range(window_size):
                gx = px - half + wx
                if 0 <= gx < w and 0 <= gy < h:
                    out[:7, wy, wx] = arr[:7, gy, gx]
                else:
                    out[1, wy, wx] = 1.0
        out[7, half, half] = 1.0
        rx = max(-half, min(half, tx - px))
        ry = max(-half, min(half, ty - py))
        out[7, half + ry, half + rx] = 0.6
        return out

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
        ego = self._ego_window(grid_2d, self.map_mgr.player_pos, target_pos)
        logits, _ = self.onnx_session.run(
            None,
            {
                "grid_2d": np.asarray(ego, dtype=np.float32)[None, ...],
                "policy_flags": np.asarray(policy_flags, dtype=np.float32)[None, ...],
            },
        )
        mask = np.asarray(
            self.compute_action_mask(self.map_mgr.player_pos, target_pos, allow_destroy, max_break_cost),
            dtype=np.float32,
        )
        masked_logits = logits[0] + (1.0 - mask) * (-1e9)
        return int(np.argmax(masked_logits))

    async def execute_task(
        self,
        task: MoveDecisionTask,
        bridge: Any,
        on_progress: Optional[Any] = None,
    ) -> MoveDecisionResult:
        """在真实地图上规划，交给游戏 Mod 执行；绝不在 Python 侧改坐标假装移动。"""
        target = task.target or {}
        target_id = str(target.get("id", ""))
        allow_destroy = bool((task.path_policy or {}).get("allow_destroy_obstacles", False))
        max_break_cost = int((task.path_policy or {}).get("max_break_cost", 3))

        target_pos: Optional[Tuple[int, int]] = None
        if target.get("type") == "entity":
            entity = self.ent_mgr.entities.get(target_id)
            if entity is None and str(target.get("kind") or "") != "monster":
                # NPC 可能刚走出当前地图；让 Mod 用真实村民位置跨图追过去。
                name = str(target.get("name") or target_id.split(":", 1)[-1])
                try:
                    ack = await asyncio.to_thread(bridge.track_npc, name)
                except Exception:  # noqa: BLE001
                    ack = {"ok": False}
                if ack.get("ok"):
                    return MoveDecisionResult(
                        task_id=task.task_id,
                        status="completed",
                        position=self.map_mgr.player_pos,
                        interaction_result="skipped",
                        target_reached=True,
                    )
                return MoveDecisionResult(
                    task_id=task.task_id,
                    status="failed",
                    position=self.map_mgr.player_pos,
                    interaction_result="failed",
                    target_reached=False,
                    failure_reason="target_missing",
                )
            if entity is None:
                return MoveDecisionResult(
                    task_id=task.task_id,
                    status="failed",
                    position=self.map_mgr.player_pos,
                    interaction_result="failed",
                    target_reached=False,
                    failure_reason="target_missing",
                )
            target_pos = entity.position
        else:
            pos = target.get("position") or []
            if isinstance(pos, (list, tuple)) and len(pos) == 2:
                target_pos = (int(pos[0]), int(pos[1]))
        if target_pos is None or not self.map_mgr.in_bounds(target_pos[0], target_pos[1]):
            return MoveDecisionResult(
                task_id=task.task_id,
                status="failed",
                position=self.map_mgr.player_pos,
                interaction_result="failed",
                target_reached=False,
                failure_reason="target_missing",
            )

        goal_cell = self.map_mgr.tiles[target_pos[1]][target_pos[0]]
        need_adjacent = bool(goal_cell.collision) or target.get("type") == "entity"
        # 跟随远处 NPC：模型只有 21×21 局部视野，不能直接追 100+ 格。
        # 用真实地图 A* 一段段接近，进入 12 格内再交给模型做最后贴脸。
        if target.get("type") == "entity" and self.mode in ("model", "hybrid"):
            dist = abs(self.map_mgr.player_pos[0] - target_pos[0]) + abs(self.map_mgr.player_pos[1] - target_pos[1])
            if dist > 12:
                return await self._track_with_astar(
                    task, bridge, target_id, allow_destroy, max_break_cost, on_progress
                )
        if self.mode in ("model", "hybrid") and self.onnx_session is not None:
            result = await self._execute_with_model(
                task, bridge, target_pos, target, need_adjacent, allow_destroy, max_break_cost, on_progress
            )
            if result is not None and result.status == "completed":
                return result
            if self.mode == "model":
                return result or MoveDecisionResult(
                    task_id=task.task_id,
                    status="failed",
                    position=self.map_mgr.player_pos,
                    interaction_result="failed",
                    target_reached=False,
                    failure_reason="blocked",
                )
            # hybrid：模型失败/卡住时回退到确定性 A*，不让模型把角色带沟里

        # 模型阶段留下的软障碍不能污染 A* 保底；否则模型一失败，A* 也会被判 unreachable。
        self._ensure_breaker_state()
        self._soft_blocked.clear()
        path = self.plan_astar(
            start=self.map_mgr.player_pos,
            goal=target_pos,
            need_adjacent=need_adjacent,
            allow_destroy=allow_destroy,
            max_break_cost=max_break_cost,
        )
        if not path:
            self.record_blocked_failure(target_id, target_pos)
            return MoveDecisionResult(
                task_id=task.task_id,
                status="failed",
                position=self.map_mgr.player_pos,
                interaction_result="failed",
                target_reached=False,
                failure_reason="unreachable",
            )

        # A* 路径里如果包含“授权可破坏”的格，必须先让角色真的用工具清掉，
        # 否则 Mod 的 move_to 只认游戏原生寻路，会被这些格挡住并返回失败。
        if allow_destroy:
            for (cx, cy) in path[1:]:
                cell = self.map_mgr.tiles[cy][cx]
                if not (cell.collision and cell.destructible):
                    continue
                if callable(on_progress):
                    on_progress(f"清掉 ({cx},{cy}) 的挡路物")
                if not await self._break_cell(bridge, cx, cy):
                    self.record_blocked_failure(target_id, (cx, cy))
                    return MoveDecisionResult(
                        task_id=task.task_id,
                        status="failed",
                        position=self.map_mgr.player_pos,
                        interaction_result="failed",
                        target_reached=False,
                        failure_reason="blocked",
                    )

        stand = path[-1]
        if callable(on_progress):
            on_progress(f"前往 {target_id or target_pos}（{max(1, len(path) - 1)} 格）")
        ack = await bridge.send_command("move_to", {"x": int(stand[0]), "y": int(stand[1])})
        ok = bool(ack.get("ok"))
        if not ok:
            self.record_blocked_failure(target_id, stand)
            return MoveDecisionResult(
                task_id=task.task_id,
                status="failed",
                position=self.map_mgr.player_pos,
                interaction_result="failed",
                target_reached=False,
                failure_reason="blocked",
            )

        self._ensure_breaker_state()
        self._fail_counts.pop(target_id, None)
        final_pos = self.map_mgr.player_pos
        try:
            state = await asyncio.to_thread(bridge.state)
            player = (state.get("meta") or {}).get("player") or {}
            if player:
                final_pos = (int(player.get("tile_x") or final_pos[0]), int(player.get("tile_y") or final_pos[1]))
                self.map_mgr.player_pos = final_pos
        except Exception:  # noqa: BLE001
            pass
        interaction_result = "skipped"
        if bool((task.interaction or {}).get("authorized", False)):
            interaction_result = await self._run_interaction(task, bridge, target_pos, target)

        return MoveDecisionResult(
            task_id=task.task_id,
            status="completed",
            position=final_pos,
            interaction_result=interaction_result,
            target_reached=True,
            steps_taken=max(0, len(path) - 1),
        )

    async def _track_with_astar(
        self,
        task: MoveDecisionTask,
        bridge: Any,
        target_id: str,
        allow_destroy: bool,
        max_break_cost: int,
        on_progress: Optional[Any] = None,
    ) -> MoveDecisionResult:
        """长距离跟随：每段用真实地图 A* 规划到目标邻格，目标移动后重规划。"""
        for attempt in range(30):
            entity = self.ent_mgr.entities.get(target_id)
            if entity is None:
                name = str(task.target.get("name") or target_id.split(":", 1)[-1])
                try:
                    ack = await asyncio.to_thread(bridge.track_npc, name)
                except Exception:  # noqa: BLE001
                    ack = {"ok": False}
                if ack.get("ok"):
                    return MoveDecisionResult(
                        task_id=task.task_id, status="completed", position=self.map_mgr.player_pos,
                        interaction_result="skipped", target_reached=True,
                    )
                return MoveDecisionResult(
                    task_id=task.task_id, status="failed", position=self.map_mgr.player_pos,
                    interaction_result="failed", target_reached=False, failure_reason="target_missing",
                )
            tx, ty = entity.position
            px, py = self.map_mgr.player_pos
            if abs(px - tx) + abs(py - ty) == 1:
                result = "skipped"
                if bool((task.interaction or {}).get("authorized", False)):
                    result = await self._run_interaction(task, bridge, (tx, ty), task.target)
                return MoveDecisionResult(
                    task_id=task.task_id, status="completed", position=(px, py),
                    interaction_result=result, target_reached=True, steps_taken=attempt * 8,
                )
            path = self.plan_astar(
                start=(px, py), goal=(tx, ty), need_adjacent=True,
                allow_destroy=allow_destroy, max_break_cost=max_break_cost,
            )
            if not path or len(path) < 2:
                return MoveDecisionResult(
                    task_id=task.task_id, status="failed", position=(px, py),
                    interaction_result="failed", target_reached=False, failure_reason="unreachable",
                )
            stand = path[-1]
            if callable(on_progress):
                on_progress(f"跟随 {target_id}：本段 {max(1, len(path) - 1)} 格，目标在 ({tx},{ty})")
            ack = await bridge.send_command("move_to", {"x": int(stand[0]), "y": int(stand[1])})
            if not ack.get("ok"):
                return MoveDecisionResult(
                    task_id=task.task_id, status="failed", position=(px, py),
                    interaction_result="failed", target_reached=False, failure_reason="blocked",
                )
            try:
                state = await asyncio.to_thread(bridge.state)
                player = (state.get("meta") or {}).get("player") or {}
                if player:
                    self.map_mgr.player_pos = (int(player.get("tile_x") or px), int(player.get("tile_y") or py))
            except Exception:  # noqa: BLE001
                pass
        return MoveDecisionResult(
            task_id=task.task_id, status="failed", position=self.map_mgr.player_pos,
            interaction_result="failed", target_reached=False, failure_reason="target_changed",
        )

    async def _execute_with_model(
        self,
        task: MoveDecisionTask,
        bridge: Any,
        target_pos: Tuple[int, int],
        target: Dict[str, Any],
        need_adjacent: bool,
        allow_destroy: bool,
        max_break_cost: int,
        on_progress: Optional[Any] = None,
    ) -> Optional[MoveDecisionResult]:
        """模型逐步决策：每步用 /step 真走一格；非法动作由硬掩码拦截。"""
        tx, ty = target_pos
        best_dist = 10 ** 9
        no_progress = 0
        for step in range(80):
            state = await asyncio.to_thread(bridge.state)
            player = (state.get("meta") or {}).get("player") or {}
            if player:
                self.map_mgr.player_pos = (int(player.get("tile_x") or 0), int(player.get("tile_y") or 0))
            # 追踪实体：目标每轮都可能移动，必须用最新真实坐标，不能拿开局坐标追到底。
            if target.get("type") == "entity":
                entity = self.ent_mgr.entities.get(str(target.get("id") or ""))
                if entity is None:
                    return None
                tx, ty = entity.position
            px, py = self.map_mgr.player_pos
            dist = abs(px - tx) + abs(py - ty)
            if dist < best_dist:
                best_dist = dist
                no_progress = 0
            else:
                no_progress += 1
            if no_progress >= 12:
                # 模型在原地打转/被动态障碍绕死：尽快交给 A*，绝不干等 200 步
                return None
            if (need_adjacent and dist == 1) or (not need_adjacent and dist == 0):
                interaction_result = "skipped"
                if bool((task.interaction or {}).get("authorized", False)):
                    interaction_result = await self._run_interaction(task, bridge, target_pos, target)
                return MoveDecisionResult(
                    task_id=task.task_id,
                    status="completed",
                    position=(px, py),
                    interaction_result=interaction_result,
                    target_reached=True,
                    steps_taken=step,
                )
            grid = self.map_mgr.to_channels_2d(target_pos)
            flags = [
                1.0 if allow_destroy else 0.0,
                1.0 if target.get("type") == "entity" else 0.0,
                px / max(1, self.map_mgr.width - 1),
                py / max(1, self.map_mgr.height - 1),
            ]
            action = self.select_action_with_onnx(grid, flags, target_pos, allow_destroy, max_break_cost)
            if action is None:
                return None
            if action <= 3:
                # 训练动作序：0上 1下 2左 3右；Mod /step 序：0上 1右 2下 3左
                dx, dy = {0: (0, -1), 1: (0, 1), 2: (-1, 0), 3: (1, 0)}[int(action)]
                mod_dir = {0: 0, 1: 2, 2: 3, 3: 1}[int(action)]
                # 同方向连续走 2~4 格：一次交给游戏 PathFindController 连续播放走路，
                # 减少每格一次 HTTP/一次动画重启造成的一顿一顿。
                run = 1
                for k in range(2, 5):
                    nx, ny = px + dx * k, py + dy * k
                    if not self.map_mgr.in_bounds(nx, ny):
                        break
                    cell = self.map_mgr.tiles[ny][nx]
                    if cell.collision or getattr(cell, "touch_warp", False):
                        break
                    if dist - k < (1 if need_adjacent else 0):
                        break
                    run = k
                ack = await bridge.step_async(mod_dir, run)
                if ack.get("ok") and ack.get("x") is not None:
                    self.map_mgr.player_pos = (int(ack["x"]), int(ack["y"]))
                if not ack.get("ok"):
                    msg = str(ack.get("result") or "")
                    if "切换场景" in msg or "淡入" in msg or "warp" in msg.lower():
                        # 传送/淡入淡出期间不是“被墙挡住”，不能记软障碍，也不能累计无进展
                        no_progress = 0
                        await asyncio.sleep(0.5)
                        continue
                    # 动态动物/临时杂物挡住：只短暂避让，几秒后允许重试，避免把唯一通路永久封死
                    self._ensure_breaker_state()
                    self._soft_blocked[(px + dx, py + dy)] = time.time() + 3.0
                    continue
            elif action == 4:
                broken = None
                for dx, dy in ((0, -1), (1, 0), (0, 1), (-1, 0)):
                    nx, ny = px + dx, py + dy
                    if not self.map_mgr.in_bounds(nx, ny):
                        continue
                    cell = self.map_mgr.tiles[ny][nx]
                    if cell.collision and cell.destructible and cell.break_cost <= max_break_cost:
                        broken = (nx, ny)
                        break
                if broken is None:
                    return None
                tool = "pickaxe"
                objs = self.map_mgr.tiles[broken[1]][broken[0]].object_ids
                obj = self.map_mgr.objects.get(objs[0]) if objs else None
                if obj is not None and obj.type == "tree":
                    tool = "axe"
                ack = await bridge.send_command(
                    "use_tool", {"tool": tool, "x": broken[0], "y": broken[1], "times": 1}
                )
                if not ack.get("ok"):
                    return None
            elif action == 5:
                target_cell = self.map_mgr.tiles[ty][tx]
                if not need_adjacent and not target_cell.collision:
                    # 空地目标不能站在旁边假装到达；继续走上去
                    await asyncio.sleep(0.05)
                    continue
                interaction_result = await self._run_interaction(task, bridge, target_pos, target)
                return MoveDecisionResult(
                    task_id=task.task_id,
                    status="completed",
                    position=(px, py),
                    interaction_result=interaction_result,
                    target_reached=True,
                    steps_taken=step,
                )
            else:
                await asyncio.sleep(0.1)
            if callable(on_progress):
                on_progress(f"模型逐步移动至 ({tx},{ty})，已走 {step + 1} 格")
        return MoveDecisionResult(
            task_id=task.task_id,
            status="failed",
            position=self.map_mgr.player_pos,
            interaction_result="failed",
            target_reached=False,
            failure_reason="blocked",
            steps_taken=200,
        )

    async def _break_cell(self, bridge: Any, x: int, y: int) -> bool:
        """用真实工具动作清掉一格可破坏障碍，并同步只读地图里的残余物体。"""
        cell = self.map_mgr.tiles[y][x]
        obj = None
        for oid in cell.object_ids:
            candidate = self.map_mgr.objects.get(oid)
            if candidate is not None and candidate.destructible:
                obj = candidate
                break
        otype = obj.type if obj is not None else ""
        if otype == "tree":
            tool = "axe"
        elif otype in ("stone", "resource_clump"):
            tool = "pickaxe"
        elif otype in ("weed", "grass"):
            tool = "scythe"
        else:
            tool = "pickaxe"
        ack = await bridge.send_command(
            "use_tool", {"tool": tool, "x": int(x), "y": int(y), "times": 10}
        )
        if not ack.get("ok"):
            return False
        for oid in list(cell.object_ids):
            self.map_mgr.remove_object(oid)
        return True

    async def _run_interaction(
        self,
        task: MoveDecisionTask,
        bridge: Any,
        target_pos: Tuple[int, int],
        target: Dict[str, Any],
    ) -> str:
        interaction = task.interaction or {}
        tool = str(interaction.get("tool") or "").strip()
        action = str(interaction.get("input") or "").strip().lower()
        if target.get("type") == "entity":
            ack = await bridge.send_command("interact", {"npc": str(target.get("name") or target.get("id") or "")})
        elif tool or action in ("left_click", "use_tool", "tool"):
            ack = await bridge.send_command(
                "use_tool", {"tool": tool or "axe", "x": int(target_pos[0]), "y": int(target_pos[1])}
            )
        else:
            ack = await bridge.send_command(
                "interact", {"x": int(target_pos[0]), "y": int(target_pos[1])}
            )
        return "success" if ack.get("ok") else "failed"
