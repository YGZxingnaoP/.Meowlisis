"""MineTask 动作层：攻击/进食/找目标/敲石/下梯。"""
from __future__ import annotations

import re
import time
from typing import Tuple

from ..executor_v2 import ExecResult
from .mine_base import ROCK_NAMES

# fight 结果里的计数（C# 侧统一格式：挥了 N 下，打倒 M 只）
_SWING_RE = re.compile(r"挥了\s*(\d+)\s*下")
_KILL_RE = re.compile(r"打倒\s*(\d+)\s*只")

class MineCombatMixin:
    def _descend(self, tile: Tuple[int, int], result: ExecResult) -> bool:
        map_name = self._map()
        if not self._walk_adjacent(map_name, tile, result):
            return False
        self._say(f"下梯子 {tile}")
        before = map_name
        resp = self.executor._command("interact", {"x": tile[0], "y": tile[1]}, timeout=60.0)
        result.steps += 1
        dead = time.time() + 15
        while time.time() < dead:
            if self._stopping():
                result.message = "收到停止信号，取消下梯"
                return False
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
        before_payload = self._payload(map_name, max_age=0.4)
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
            # 刚敲过：缓存作废，重新拉一次确认这块石头真的没了
            self._payload_cache = None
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
            if self.rocks % 3 == 0:
                self.executor._pickup_debris(radius=4, progress=self.progress,
                                             abort_if=lambda: self._has_threat(5))
            now = self._ore_count()
            gained = max(0, now - self._ore_baseline)
            if gained:
                self.ores_gained += gained
                self._ore_baseline = now
            result.ok = True
            return True
        return False

    def _has_threat(self, radius: int = 5) -> bool:
        """半径内有没有活威胁怪（捡掉落物/做别的事时用来让位给战斗）。"""
        me = self._pos()
        for n in (self._meta().get("npcs") or []):
            if not n.get("monster") or n.get("threat") is False or n.get("shell_closed"):
                continue
            try:
                mx, my = int(n.get("x")), int(n.get("y"))
            except (TypeError, ValueError):
                continue
            if abs(mx - me[0]) + abs(my - me[1]) <= radius:
                return True
        return False

    @staticmethod
    def _combat_interrupted(result: ExecResult) -> bool:
        """动作结果里带“被攻击/怪物逼近/赶紧撤退”= 该立刻拔剑，而不是继续敲下一块。"""
        msg = str(getattr(result, "message", "") or "")
        return any(k in msg for k in ("被攻击", "怪物逼近", "赶紧撤退"))

    def _should_counter(self, result: ExecResult) -> bool:
        """动作失败是不是因为身边有怪（含 MD 走不动、Mod 报怪物逼近）。"""
        return self._combat_interrupted(result) or self._has_threat(6)

    def _counter_attack(self, result: ExecResult, radius: int = 6) -> ExecResult:
        self._say("动作被怪打断，先清怪")
        self._fight_nearby(result, radius, max_seconds=12)
        return result

    def _ignored(self, tile: Tuple[int, int]) -> bool:
        exp = self._combat_ignore.get(tile)
        if not exp:
            return False
        if exp < time.time():
            self._combat_ignore.pop(tile, None)
            return False
        return True

    def _remember_ignored(self, radius: int) -> None:
        """打不到/被挡的怪先忽略 10 秒，别让 MineTask 死磕同一只。"""
        me = self._pos()
        until = time.time() + 10.0
        for n in (self._meta().get("npcs") or []):
            if not n.get("monster"):
                continue
            try:
                mx, my = int(n.get("x")), int(n.get("y"))
            except (TypeError, ValueError):
                continue
            if abs(mx - me[0]) + abs(my - me[1]) <= max(4, radius):
                self._combat_ignore[(mx, my)] = until

    def _fight_nearby(self, result: ExecResult, radius: int, max_seconds: int = 12) -> bool:
        resp = self.executor._command("fight", {"radius": int(radius), "min_health_percent": 40,
                                                "max_seconds": int(max_seconds)}, timeout=25.0)
        result.steps += 1
        result.action = "fight"
        text = str(resp.get("result") or "")
        result.message = text[:500]
        sw = _SWING_RE.search(text)
        kl = _KILL_RE.search(text)
        swings = int(sw.group(1)) if sw else 0
        kills = int(kl.group(1)) if kl else 0
        if kills:
            self.kills += kills
        result.ok = bool(resp.get("ok")) or kills > 0
        if swings == 0 and kills == 0:
            # 0 挥剑 0 击杀：不把它当“打过了”，记下来换目标，避免 _engage_nearby 死锁
            self._combat_stall += 1
            self._remember_ignored(radius)
            if self._combat_stall >= 2:
                self._combat_stall = 0
            return False
        self._combat_stall = 0
        return True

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
            if self._ignored((mx, my)):
                continue
            if abs(mx - me[0]) + abs(my - me[1]) <= 1:
                close.append((mx, my, m))
        if not close:
            return False
        self._say(f"贴身的怪 {close[0][0]},{close[0][1]}，交给 fight 处理")
        return self._fight_nearby(result, 2, max_seconds=8)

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

    def _engage_nearby(self, result: ExecResult, radius: int = 4) -> bool:
        """半径内的活怪交给 fight；被忽略/缩壳/远处的怪不触发，避免死锁。"""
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
            if self._ignored((mx, my)):
                continue
            if abs(mx - me[0]) + abs(my - me[1]) <= radius:
                any_monster = True
                break
        if not any_monster:
            return False
        self._say(f"附近有怪，交给 fight（半径 {radius}）")
        return self._fight_nearby(result, radius, max_seconds=12)
