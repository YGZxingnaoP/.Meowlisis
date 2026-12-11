"""MineTask：在真实矿层里循环找梯子/敲石头/打怪，直到层数、矿物或 session 时间达标。"""
from __future__ import annotations

from ..executor_v2 import ExecResult
from ..game_clock import format_clock
from .mine_base import LADDER, SHAFT, MineTaskBase
from .mine_combat import MineCombatMixin

class MineTask(MineCombatMixin, MineTaskBase):
    def _finish_and_leave(self, result: ExecResult) -> ExecResult:
        left = bool(self._leave(result))
        result.action = "leave_mine"
        if left:
            self.stop_reason += "；已离开矿洞"
            result.ok = True
            result.message = self.stop_reason
        else:
            detail = str(result.message or "").strip()
            fail_msg = f"尝试离开矿洞失败：{detail}" if detail else "尝试离开矿洞失败，仍在矿层"
            self.stop_reason += f"；{fail_msg}"
            result.ok = False
            result.needs_escalation = True
            result.escalation_reason = fail_msg[:300]
            result.message = self.stop_reason
        return result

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
        if self._stopping():
            self.done, self.stop_reason = True, "收到停止信号"
            result.ok = True
            result.action = "stopped"
            result.message = self.stop_reason
            return result
        clock = self._clock(meta)
        player = meta.get("player") or {}
        energy = int(player.get("energy") or 0)
        health = int(player.get("health") or 0)
        max_health = max(1, int(player.get("max_health") or 1))
        prev_health = int(getattr(self, "_last_health", 0) or 0)
        took_damage = prev_health > 0 and health < prev_health
        self._last_health = health
        free_slots = max(0, int(player.get("inventory_slots") or 12) - int(player.get("used_slots") or 0))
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
            return self._finish_and_leave(result)

        # 先处理身边的怪/吃东西，再拉全图：打怪路径完全不碰 /world/location 的全图序列化
        if self._attack_adjacent(result):
            return result
        if self._eat_if_hurt(result):
            return result
        if self._engage_nearby(result, radius=(10 if took_damage else 4)):
            return result
        if self._stopping():
            self.done, self.stop_reason = True, "收到停止信号"
            result.ok = True
            result.action = "stopped"
            result.message = self.stop_reason
            return result

        payload = self._payload(self._map(meta), max_age=0.4)
        tiles = self._tiles(payload)
        me = self._pos(meta)

        down = (tiles.get(LADDER) or []) + (tiles.get(SHAFT) or [])
        down = [t for t in down if t not in self.blocked_tiles]
        if down:
            down.sort(key=lambda t: abs(t[0] - me[0]) + abs(t[1] - me[1]))
            if self._descend(down[0], result):
                return result
            if self._should_counter(result):
                return self._counter_attack(result)

        stones = self._reachable(self._map(meta), payload, self._rock_tiles(payload))
        for _, stone, _ in stones[:4]:
            if self._mine(stone, result):
                return result
            if self._should_counter(result):
                return self._counter_attack(result)

        boulders = [t for t in self._boulder_tiles(payload) if t not in self.blocked_boulders]
        for _, tile, _ in self._reachable(self._map(meta), payload, boulders)[:2]:
            if self._mine(tile, result, boulder=True):
                return result
            if self._should_counter(result):
                return self._counter_attack(result)
            self.blocked_boulders.add(tile)

        if self._attack_adjacent(result):
            return result

        if down:
            if self._descend(down[0], result):
                return result
            if self._should_counter(result):
                return self._counter_attack(result)
        self.done = True
        self.stop_reason = "这一层没有可走到的梯子/石头/怪，先离开再换层"
        return self._finish_and_leave(result)
