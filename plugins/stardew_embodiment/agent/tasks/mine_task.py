# -*- coding: utf-8 -*-
"""MineTask：在真实矿层里循环找梯子/敲石头/打怪，直到层数、矿物或 session 时间达标。

设计约束（用户确认）：
- 不传送、不瞬移；移动一律由 MD 走到真实相邻格，动作只发 use_tool / interact / leave_mine。
- 循环内 0 次主 LLM；session 由 LLM 指定游戏小时，到点/受阻才交 LLM 审查。
- 矿洞内 WT 仍负责感知与动作指导；这里只负责把 descend_mine 落到真实格子上。
"""
from __future__ import annotations

from ..executor_v2 import ExecResult
from ..game_clock import format_clock
from .mine_base import LADDER, SHAFT, MineTaskBase
from .mine_combat import MineCombatMixin


class MineTask(MineCombatMixin, MineTaskBase):
    # ---------------- 主步骤 ----------------
    def step(self) -> ExecResult:
        result = ExecResult(mode="mine_task")
        if self.done:
            result.ok = True
            result.message = f"挖矿 session 已结束：{self.stop_reason}"
            return result
        meta = self._meta()
        if not meta:
            result.message = "读不到游戏状态"
            return result
        clock = self._clock(meta)
        player = meta.get("player") or {}
        energy = int(player.get("energy") or 0)
        health = int(player.get("health") or 0)
        max_health = max(1, int(player.get("max_health") or 1))
        prev_health = int(getattr(self, "_last_health", 0) or 0)
        took_damage = prev_health > 0 and health < prev_health
        self._last_health = health
        free_slots = max(0, int(player.get("inventory_slots") or 36) - int(player.get("used_slots") or 0))
        if self.in_mine() and not self.started_clock:
            self.started_clock = clock
            self._ore_baseline = self._ore_count(meta)
        if not self.in_mine() and free_slots <= 0:
            self.done, self.stop_reason = True, "背包已满，先回地面存/出货"
            result.ok = True
            result.message = self.stop_reason
            result.action = "leave_mine"
            return result
        if not self.in_mine():
            if not self._enter_mine(result):
                self.done = True
                self.stop_reason = result.message or "进不了矿洞"
                return result
            result.ok = True
            result.action = "enter_mine"
            result.message = f"进入第 {self.level_of(self._map())} 层"
            return result

        # 停止条件
        level = self.level_of(self._map(meta))
        if self.target_floor and level >= self.target_floor:
            self.done, self.stop_reason = True, f"到达目标第 {self.target_floor} 层"
        elif self.target_ores and self.ores_gained >= self.target_ores:
            self.done, self.stop_reason = True, f"挖到 {self.ores_gained} 个矿石"
        elif health < max_health * 0.4:
            self.done, self.stop_reason = True, f"血量只剩 {health}/{max_health}，先撤"
        elif free_slots <= 0:
            self.done, self.stop_reason = True, "背包已满，先回地面存/出货"
        elif self._session_over(clock):
            self.done, self.stop_reason = True, f"本段挖矿到点（{format_clock(clock)}）"
        elif energy < 20:
            self.done, self.stop_reason = True, f"体力只剩 {energy}"
        elif clock >= 2300:
            self.done, self.stop_reason = True, "已经 23:00，该回去了"
        if self.done:
            self._leave(result)
            self.stop_reason += "；已尝试离开矿洞"
            result.ok = True
            result.message = self.stop_reason
            result.action = "leave_mine"
            return result

        payload = self._payload(self._map(meta))
        tiles = self._tiles(payload)
        me = self._pos(meta)

        # 0) 保命：贴身的怪先反击；血量低于 60% 先吃回血食物；6 格内主动找怪打
        if self._attack_adjacent(result):
            return result
        if self._eat_if_hurt(result):
            return result
        if self._engage_nearby(result, radius=(12 if took_damage else 2)):
            return result

        # 1) 有梯子/竖井就下
        down = (tiles.get(LADDER) or []) + (tiles.get(SHAFT) or [])
        down = [t for t in down if t not in self.blocked_tiles]
        if down:
            down.sort(key=lambda t: abs(t[0] - me[0]) + abs(t[1] - me[1]))
            if self._descend(down[0], result):
                return result

        # 2) 敲最近的石头/矿脉
        stones = self._reachable(self._map(meta), payload, self._rock_tiles(payload))
        for _, stone, _ in stones[:4]:
            if self._mine(stone, result):
                return result

        # 3) 敲巨石
        boulders = [t for t in self._boulder_tiles(payload) if t not in self.blocked_boulders]
        for _, tile, _ in self._reachable(self._map(meta), payload, boulders)[:2]:
            if self._mine(tile, result, boulder=True):
                return result
            self.blocked_boulders.add(tile)

        # 4) 贴身的怪先挥一下（只打相邻，不用 fight 的长循环）
        if self._attack_adjacent(result):
            return result

        # 5) 都没了：这一层可能要把怪清完/换层；先尝试直接下一次
        if down:
            if self._descend(down[0], result):
                return result
        self.done = True
        self.stop_reason = "这一层没有可走到的梯子/石头/怪，先离开再换层"
        self._leave(result)
        result.ok = True
        result.action = "leave_mine"
        result.message = self.stop_reason
        return result
