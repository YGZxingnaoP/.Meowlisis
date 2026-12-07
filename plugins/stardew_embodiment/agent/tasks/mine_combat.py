# -*- coding: utf-8 -*-
"""MineTask 动作层：攻击/进食/找目标/敲石/下梯。

从 `agent/mine_task.py` 拆出，行为不变；依赖 `MineTaskBase` 提供的状态与寻路辅助。
"""
from __future__ import annotations

import time
from typing import Tuple

from ..executor_v2 import ExecResult
from .mine_base import ROCK_NAMES


class MineCombatMixin:
    def _descend(self, tile: Tuple[int, int], result: ExecResult) -> bool:
        map_name = self._map()
        if not self._walk_adjacent(map_name, tile, result):
            return False
        self._say(f"下梯子 {tile}")
        before = map_name
        # 用 interact 踩梯子/竖井；不要用 explore_mine（它可能进战斗循环）
        resp = self.executor._command("interact", {"x": tile[0], "y": tile[1]}, timeout=60.0)
        result.steps += 1
        dead = time.time() + 15
        while time.time() < dead:
            if self._map() != before:
                break
            time.sleep(0.4)
        if self._map() != before:
            self.floors_done += 1
            self._floor_rocks = 0
            self._say(f"到达第 {self.level_of(self._map())} 层")
            result.ok = True
            result.action = "descend_mine"
            result.message = f"下到第 {self.level_of(self._map())} 层"
            return True
        self.blocked_tiles.add(tile)
        result.message = str(resp.get("result") or "梯子没反应")[:200]
        return False

    def _mine(self, tile: Tuple[int, int], result: ExecResult, boulder: bool = False) -> bool:
        map_name = self._map()
        if not self._walk_adjacent(map_name, tile, result):
            return False
        before_payload = self._payload(map_name)
        exists = any((int(o.get("x") or 0), int(o.get("y") or 0)) == tile
                     and str(o.get("name") or "") in ROCK_NAMES
                     for o in (before_payload.get("objects") or []))
        if not exists and not boulder:
            return False
        tool = "pickaxe"
        times = 25 if boulder else 3
        self._say(f"敲{'巨石' if boulder else '石头'} {tile}")
        resp = self.executor._command("use_tool", {"tool": tool, "x": tile[0], "y": tile[1], "times": times},
                                      timeout=180.0)
        result.steps += 1
        result.action = "mine_rock"
        result.message = str(resp.get("result") or "")[:300]
        if resp.get("ok"):
            after_payload = self._payload(self._map())
            still = any((int(o.get("x") or 0), int(o.get("y") or 0)) == tile
                        and str(o.get("name") or "") in ROCK_NAMES
                        for o in (after_payload.get("objects") or []))
            if still:
                self.blocked_tiles.add(tile)
                result.message = (result.message + "（目标还在，可能没敲到）")[:300]
                return False
            if boulder:
                self.boulders += 1
            else:
                self.rocks += 1
                self._floor_rocks += 1
            # 掉落物不必每块都绕一圈捡；每 3 块捡一次近处的，避免把挖矿拖慢。
            if self.rocks % 3 == 0:
                self.executor._pickup_debris(radius=4, progress=self.progress)
            now = self._ore_count()
            gained = max(0, now - self._ore_baseline)
            if gained:
                self.ores_gained += gained
                self._ore_baseline = now
            result.ok = True
            return True
        return False

    def _fight_nearby(self, result: ExecResult, radius: int) -> bool:
        resp = self.executor._command("fight", {"radius": int(radius), "min_health_percent": 40,
                                                "max_seconds": 2}, timeout=12.0)
        result.steps += 1
        result.action = "fight"
        result.message = str(resp.get("result") or "")[:500]
        result.ok = bool(resp.get("ok"))
        return result.ok

    def _attack_adjacent(self, result: ExecResult) -> bool:
        meta = self._meta()
        me = self._pos(meta)
        close = []
        for m in (meta.get("npcs") or []):
            if not m.get("monster"):
                continue
            if m.get("threat") is False or m.get("shell_closed"):
                continue
            try:
                mx, my = int(m.get("x")), int(m.get("y"))
            except (TypeError, ValueError):
                continue
            if abs(mx - me[0]) + abs(my - me[1]) <= 1:
                close.append((mx, my, m))
        if not close:
            return False
        self._say(f"贴身的怪 {close[0][0]},{close[0][1]}，交给 fight 处理")
        return self._fight_nearby(result, 2)

    def _eat_if_hurt(self, result: ExecResult) -> bool:
        meta = self._meta()
        p = meta.get("player") or {}
        health = int(p.get("health") or 0)
        max_health = max(1, int(p.get("max_health") or 1))
        if health >= max_health * 0.6:
            return False
        foods = []
        for it in (meta.get("inventory") or []):
            try:
                edible = int(it.get("edible") or 0)
            except (TypeError, ValueError):
                edible = 0
            if edible > 0 and int(it.get("count") or 0) > 0:
                foods.append((edible, str(it.get("name") or "")))
        if not foods:
            return False
        foods.sort(reverse=True)
        self._say(f"血量 {health}/{max_health}，吃 {foods[0][1]} 回血")
        resp = self.executor._command("eat", {"item": foods[0][1]}, timeout=60.0)
        result.steps += 1
        result.action = "eat"
        result.message = str(resp.get("result") or "")[:200]
        if resp.get("ok"):
            result.ok = True
            return True
        return False

    def _engage_nearby(self, result: ExecResult, radius: int = 2) -> bool:
        """只有贴身/两格内的活怪才交给 fight；被墙围住的远处怪不触发战斗。"""
        meta = self._meta()
        me = self._pos(meta)
        any_monster = False
        for n in (meta.get("npcs") or []):
            if not n.get("monster"):
                continue
            if n.get("threat") is False or n.get("shell_closed"):
                continue
            try:
                mx, my = int(n.get("x")), int(n.get("y"))
            except (TypeError, ValueError):
                continue
            if abs(mx - me[0]) + abs(my - me[1]) <= radius:
                any_monster = True
                break
        if not any_monster:
            return False
        self._say(f"附近有怪，交给 fight（半径 {radius}）")
        # 只要附近有活怪，这一 tick 就不允许继续挖矿：fight 成功或失败都先回到步骤开头重新判断。
        self._fight_nearby(result, radius)
        return True
