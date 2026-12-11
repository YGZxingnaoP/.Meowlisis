"""MineTask 基础层：数据类字段、状态/地图读取、停止条件、到达与离开。"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from ..executor_v2 import ExecResult, StardewExecutorV2
from ..game_clock import clock_minutes, format_clock, game_minutes_to_real_seconds, parse_clock
from ..rest_client import StardewRestClient, StardewRestError
from ..world_data import WorldData

MINE_NAME_RE = re.compile(r"(?:UndergroundMine|MineShaft)(\d+)", re.IGNORECASE)
LADDER, SHAFT, EXIT, ELEVATOR = 173, 174, 115, 112
ORE_IDS = {"378", "380", "382", "384", "386", "535", "536", "537", "538", "749", "750", "751", "764", "765"}
ROCK_NAMES = ("Stone", "Copper Node", "Iron Node", "Gold Node", "Iridium Node", "Coal", "Geode Node")

@dataclass
class MineTaskBase:
    executor: StardewExecutorV2
    world: WorldData
    rest: StardewRestClient
    target_floor: int = 0
    target_ores: int = 0
    game_hours: float = 3.0
    progress: Optional[Any] = None
    wt_guidance: Optional[Dict[str, Any]] = None
    # 控制层注入：返回 True 表示玩家点了停止，跨图/等待循环里要立刻放弃
    should_stop: Optional[Any] = None
    started_ts: float = field(default_factory=time.time)
    started_clock: int = 0
    floors_done: int = 0
    ores_gained: int = 0
    rocks: int = 0
    boulders: int = 0
    kills: int = 0
    done: bool = False
    stop_reason: str = ""
    last_action: str = ""
    blocked_tiles: set = field(default_factory=set)
    blocked_boulders: set = field(default_factory=set)
    _last_map: str = ""
    _floor_rocks: int = 0
    _ore_baseline: int = 0
    _reviewed: bool = False
    # 打不动/够不着的怪：坐标 -> 忽略到期时间（time.time()）
    _combat_ignore: Dict[Tuple[int, int], float] = field(default_factory=dict)
    _combat_stall: int = 0
    # 0.08s tick 下别把 /state 和整图 JSON 拉爆：短 TTL 缓存，动作后主动失效
    _meta_cache: Any = None
    _payload_cache: Any = None

    def _stopping(self) -> bool:
        """玩家点了停止？长任务在跨图/等待循环里必须消费它。"""
        cb = self.should_stop
        if not callable(cb):
            return False
        try:
            return bool(cb())
        except Exception:  # noqa: BLE001 - 停止检查失败按“继续”处理
            return False

    def _meta(self) -> Dict[str, Any]:
        now = time.time()
        cache = getattr(self, "_meta_cache", None)
        if cache and (now - cache[0]) <= 0.15:
            return dict(cache[1])
        try:
            meta = dict((self.rest.state().get("meta") or {}))
        except StardewRestError:
            return {}
        self._meta_cache = (now, meta)
        return dict(meta)

    def _map(self, meta: Optional[Dict[str, Any]] = None) -> str:
        meta = meta or self._meta()
        return str((meta.get("player") or {}).get("location") or "")

    def _pos(self, meta: Optional[Dict[str, Any]] = None) -> Tuple[int, int]:
        meta = meta or self._meta()
        p = meta.get("player") or {}
        return int(p.get("tile_x") or 0), int(p.get("tile_y") or 0)

    def _clock(self, meta: Optional[Dict[str, Any]] = None) -> int:
        meta = meta or self._meta()
        return parse_clock((meta.get("game") or {}).get("time") or 600)

    @staticmethod
    def level_of(map_name: str) -> int:
        m = MINE_NAME_RE.search(str(map_name or ""))
        return int(m.group(1)) if m else 0

    def in_mine(self) -> bool:
        return bool(self.level_of(self._map()))

    def brief(self) -> Dict[str, Any]:
        meta = self._meta()
        p = meta.get("player") or {}
        clock = self._clock(meta)
        wt = self.wt_guidance or {}
        wt_action = wt.get("arrival_action") or {}
        wt_dest = wt.get("destination") or {}
        return {
            "kind": "mine",
            "wt_mode": wt.get("destination_resolution_mode") or "",
            "wt_primitive": wt_action.get("primitive_cmd") or "",
            "wt_destination": wt_dest.get("map_name") or "",
            "target_floor": self.target_floor,
            "target_ores": self.target_ores,
            "game_hours": self.game_hours,
            "current_level": self.level_of(self._map(meta)),
            "floors_done": self.floors_done,
            "ores_gained": self.ores_gained,
            "rocks": self.rocks,
            "boulders": self.boulders,
            "kills": self.kills,
            "clock": format_clock(clock),
            "energy": p.get("energy"),
            "done": self.done,
            "stop_reason": self.stop_reason,
        }

    def _say(self, text: str) -> None:
        if callable(self.progress):
            try:
                self.progress(str(text)[:160])
            except Exception:
                pass

    def _session_over(self, clock: int) -> bool:
        if self.game_hours <= 0:
            return False
        elapsed = clock_minutes(clock) - clock_minutes(self.started_clock)
        if elapsed < 0:
            elapsed += 24 * 60
        if elapsed >= int(self.game_hours * 60):
            return True
        max_real = game_minutes_to_real_seconds(self.game_hours * 60) * 2.0 + 60
        return (time.time() - self.started_ts) > max_real

    def _payload(self, map_name: str, max_age: float = 0.0) -> Dict[str, Any]:
        now = time.time()
        cache = getattr(self, "_payload_cache", None)
        if cache and cache[0] == map_name and (now - cache[1]) <= max_age:
            return cache[2]
        try:
            payload = self.rest.location(map_name)
            if payload:
                self._payload_cache = (map_name, now, payload)
                return payload
        except StardewRestError:
            pass
        try:
            return self.world.map_payload(map_name) or {}
        except Exception:
            return {}

    @staticmethod
    def _tiles(payload: Dict[str, Any]) -> Dict[int, List[Tuple[int, int]]]:
        out: Dict[int, List[Tuple[int, int]]] = {}
        layers = (payload.get("map") or {}).get("layers") or []
        for layer in layers:
            idx = layer.get("tile_index") or []
            for y, row in enumerate(idx):
                if not isinstance(row, list):
                    continue
                for x, tile in enumerate(row):
                    try:
                        t = int(tile)
                    except (TypeError, ValueError):
                        continue
                    if t in (LADDER, SHAFT, EXIT, ELEVATOR):
                        out.setdefault(t, []).append((x, y))
        return out

    @staticmethod
    def _objects(payload: Dict[str, Any], name: str) -> List[Tuple[int, int]]:
        out = []
        for o in payload.get("objects") or []:
            if str(o.get("name") or "") == name:
                out.append((int(o.get("x") or 0), int(o.get("y") or 0)))
        return out

    @classmethod
    def _rock_tiles(cls, payload: Dict[str, Any]) -> List[Tuple[int, int]]:
        out = []
        for o in payload.get("objects") or []:
            if str(o.get("name") or "") in ROCK_NAMES:
                out.append((int(o.get("x") or 0), int(o.get("y") or 0)))
        return out

    @staticmethod
    def _boulder_tiles(payload: Dict[str, Any]) -> List[Tuple[int, int]]:
        out = []
        for c in payload.get("resource_clumps") or []:
            try:
                parent = int(c.get("parent_sheet_index") or 0)
            except (TypeError, ValueError):
                parent = 0
            if parent not in (752, 754, 756, 758):
                continue
            tiles = c.get("tiles")
            if isinstance(tiles, list) and tiles:
                for t in tiles:
                    if isinstance(t, (list, tuple)) and len(t) >= 2:
                        out.append((int(t[0]), int(t[1])))
            else:
                bx, by = int(c.get("x") or 0), int(c.get("y") or 0)
                bw, bh = int(c.get("width") or 2), int(c.get("height") or 2)
                for yy in range(by, by + max(1, bh)):
                    for xx in range(bx, bx + max(1, bw)):
                        out.append((xx, yy))
        return out

    def _reachable(self, map_name: str, payload: Dict[str, Any], targets: List[Tuple[int, int]],
                   max_check: int = 30) -> List[Tuple[int, Tuple[int, int], int]]:
        """返回 [(距离, 目标格, 站格)]，只保留真实可站且可达的目标。"""
        me = self._pos()
        targets = sorted(targets, key=lambda t: abs(t[0] - me[0]) + abs(t[1] - me[1]))[:16]
        map_obj = None
        if getattr(self.executor, "move_v3", None) is not None:
            try:
                map_obj = self.executor.move_v3.service.load_map(payload, map_name)
            except Exception:
                map_obj = None
        scored = []
        for tile in targets:
            if tile in self.blocked_tiles:
                continue
            stand = self.executor._adjacent_stand(map_name, tile)
            if stand is None:
                continue
            dist = abs(tile[0] - me[0]) + abs(tile[1] - me[1])
            if map_obj is not None:
                try:
                    path = self.executor.move_v3.service.plan_astar(
                        map_obj, me, stand, allow_destroy=True, max_break_cost=6)
                    if path:
                        dist = len(path)
                    else:
                        continue
                except Exception:
                    pass
            scored.append((dist, tile, stand))
            if len(scored) >= max_check:
                break
        scored.sort(key=lambda x: x[0])
        return scored

    def _walk_adjacent(self, map_name: str, tile: Tuple[int, int], result: ExecResult) -> bool:
        if tile in self.blocked_tiles:
            return False
        stand = self.executor._adjacent_stand(map_name, tile)
        if stand is None:
            self.blocked_tiles.add(tile)
            return False
        me = self._pos()
        if abs(stand[0] - me[0]) + abs(stand[1] - me[1]) > 0:
            if not self.executor._walk_to(stand, result, self.progress):
                self.blocked_tiles.add(tile)
                return False
        # 刚走完必须读新位置：0.15s 的 meta 缓存会让短距离走路拿到走之前的坐标，误判“没走到”
        self._meta_cache = None
        me = self._pos()
        if abs(tile[0] - me[0]) + abs(tile[1] - me[1]) > 1:
            self.blocked_tiles.add(tile)
            return False
        return True

    def _enter_mine(self, result: ExecResult) -> bool:
        meta = self._meta()
        cur = self._map(meta)
        if self.level_of(cur):
            if not self.started_clock:
                self.started_clock = self._clock(meta)
                self._ore_baseline = self._ore_count(meta)
            return True
        if self._stopping():
            result.message = "收到停止信号，取消进矿"
            return False
        if cur != "Mine":
            self._say("先去矿洞入口")
            if not self.executor._travel("Mine", result, self.progress):
                return False
        if self._stopping():
            result.message = "收到停止信号，取消进矿"
            return False
        if not self.executor._ensure_at_mine_entrance(result, self.progress):
            return False
        if self._stopping():
            result.message = "收到停止信号，取消进矿"
            return False
        self._say("进入矿洞")
        before = self._map()
        entry = None
        try:
            if self.world is not None:
                for a in self.world.tile_properties("Mine", "Action"):
                    val = str(a.get("value") or "")
                    if val.startswith("Mine") and not val.startswith(("MineElevator", "Minecart")):
                        entry = (int(a["x"]), int(a["y"]))
                        break
        except Exception:
            entry = None
        if entry is not None:
            if not self._walk_adjacent("Mine", entry, result):
                result.message = result.message or "走不到矿洞入口"
                return False
            if self._stopping():
                result.message = "收到停止信号，取消进矿"
                return False
            self.executor._command("interact", {"x": entry[0], "y": entry[1]}, timeout=60.0)
        else:
            result.message = "找不到 Mine 入口动作格（Action=Mine）"
            return False
        dead = time.time() + 25
        while time.time() < dead:
            if self._stopping():
                result.message = "收到停止信号，取消进矿"
                return False
            cur = self._map()
            if self.level_of(cur) and cur != before:
                break
            time.sleep(0.5)
        if self._stopping():
            result.message = "收到停止信号，取消进矿"
            return False
        if not self.level_of(self._map()):
            result.message = "没能进入矿洞（interact 入口格没反应）"
            return False
        self._floor_rocks = 0
        self.started_clock = self._clock()
        self._ore_baseline = self._ore_count()
        return True

    def _ore_count(self, meta: Optional[Dict[str, Any]] = None) -> int:
        meta = meta or self._meta()
        total = 0
        for it in (meta.get("inventory") or []):
            if str(it.get("id") or "") in ORE_IDS:
                total += int(it.get("count") or 0)
        return total

    def _leave(self, result: ExecResult) -> bool:
        meta = self._meta()
        map_name = self._map(meta)
        try:
            menu = (meta.get("menu") or {})
            if str(menu.get("type") or "") == "Dialogue" and menu.get("options"):
                opts = list(menu.get("options") or [])
                choice = next((i for i, o in enumerate(opts) if "离开" in str(o) or "Leave" in str(o)), 0)
                self.rest.command("dialogue", {"choice": choice}, timeout=60.0)
                time.sleep(1.0)
                meta = self._meta()
                map_name = self._map(meta)
                if not self.level_of(map_name):
                    result.ok = True
                    return True
        except StardewRestError:
            pass
        payload = self._payload(map_name)
        exits = self._tiles(payload).get(EXIT) or []
        if exits:
            me = self._pos(meta)
            exits.sort(key=lambda t: abs(t[0] - me[0]) + abs(t[1] - me[1]))
            self._walk_adjacent(map_name, exits[0], result)
        resp = self.executor._command("leave_mine", {}, timeout=180.0)
        result.message = str(resp.get("result") or result.message)[:200]
        try:
            menu = (self.rest.state().get("meta") or {}).get("menu") or {}
            if str(menu.get("type") or "") == "Dialogue" and menu.get("options"):
                opts = list(menu.get("options") or [])
                choice = next((i for i, o in enumerate(opts) if "离开" in str(o) or "Leave" in str(o)), 0)
                self.rest.command("dialogue", {"choice": choice}, timeout=60.0)
        except StardewRestError:
            pass
        dead = time.time() + 15
        while time.time() < dead:
            if not self.level_of(self._map()):
                result.ok = True
                return True
            time.sleep(0.5)
        result.ok = False
        return False
