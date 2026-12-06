# -*- coding: utf-8 -*-
"""真实世界索引：把 Mod 只读导出的 datasets/real_world 变成运行时/训练共用的查询层。

数据来源（全部真实导出，零手工坐标）：
- locations.json / maps/*.json / mines/level_*.json  逐格地图、碰撞、物体、建筑、warps
- fishing_spots.json      真实可抛竿站立格（/world/fishing_spots）
- npcs_and_pets.json      全部 NPC 与宠物实时归属 + 当日真实 Schedule
- world_graph.json        真实跨图连通边（warps + 建筑门）
- special_maps.json       节日 / 危险矿洞 / 当前矿层

运行时可注入实时快照（update_live），训练时直接用落盘快照。
"""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATA_DIR = PLUGIN_ROOT / "datasets" / "real_world"

AREA_BY_MAP: Dict[str, str] = {
    "Farm": "farm_courtyard",
    "FarmHouse": "farmhouse_interior",
    "FarmCave": "farm_cave",
    "Greenhouse": "greenhouse",
    "Cellar": "cellar",
    "Beach": "beach_shore",
    "BeachNightMarket": "night_market",
    "Forest": "forest",
    "Woods": "secret_woods",
    "Backwoods": "backwoods",
    "Mountain": "mountain_lake",
    "Mine": "mine_entrance",
    "SkullCave": "skull_cavern_entrance",
    "Town": "town_square",
    "SeedShop": "shop_general",
    "Saloon": "shop_saloon",
    "Blacksmith": "shop_blacksmith",
    "AnimalShop": "shop_ranch",
    "Carpenter": "shop_carpenter",
    "Hospital": "clinic",
    "AdventureGuild": "adventure_guild",
    "ArchaeologyHouse": "museum",
    "FishShop": "fish_shop",
    "JojaMart": "shop_joja",
    "CommunityCenter": "community_center",
    "BathHouse_Pool": "spa",
    "Railroad": "railroad",
    "Desert": "desert",
    "IslandSouth": "island",
    "IslandWest": "island_farm",
    "Caldera": "volcano",
    "MovieTheater": "movie_theater",
    "ManorHouse": "mayor_house",
    "WizardHouse": "wizard_tower",
    "Sewer": "sewer",
    "Tunnel": "tunnel",
    "DesertFestival": "festival_grounds",
}

SHOP_MAPS: Tuple[str, ...] = (
    "SeedShop", "Saloon", "Blacksmith", "AnimalShop", "FishShop",
    "JojaMart", "Hospital", "AdventureGuild", "ArchaeologyHouse",
)
MINE_MAPS: Tuple[str, ...] = ("Mine", "SkullCave", "Caldera")


def _resolve_clock(clock: Any) -> int:
    if isinstance(clock, int):
        return clock
    s = str(clock or "").strip()
    if ":" in s:
        hh, mm = s.split(":", 1)
        try:
            return int(hh) * 100 + int(mm)
        except ValueError:
            return 600
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return 600


@dataclass
class MapInfo:
    name: str
    display: str = ""
    type: str = ""
    outdoors: bool = False
    width: int = 0
    height: int = 0


@dataclass
class WorldData:
    data_dir: Path = DEFAULT_DATA_DIR
    locations: Dict[str, MapInfo] = field(default_factory=dict)
    _maps: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    _map_index: Dict[str, Path] = field(default_factory=dict)
    fishing: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    npcs: List[Dict[str, Any]] = field(default_factory=list)
    pets: List[Dict[str, Any]] = field(default_factory=list)
    graph_edges: List[Dict[str, Any]] = field(default_factory=list)
    graph_nodes: List[Dict[str, Any]] = field(default_factory=list)
    special: Dict[str, Any] = field(default_factory=dict)
    festival_truth: Dict[str, Any] = field(default_factory=dict)
    live_weather: str = "sun"
    live_clock: int = 600
    live_map: str = ""
    npc_obs: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    npc_sched_archive: Dict[str, Dict[int, Dict[str, Any]]] = field(default_factory=dict)
    _adj: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    _crop_index: Optional[Dict[str, List[Dict[str, Any]]]] = None
    _forage_index: Optional[Dict[str, List[Dict[str, Any]]]] = None
    _lock: threading.RLock = field(default_factory=threading.RLock)
    loaded: bool = False

    # ---------------- 载入 ----------------
    def load(self, data_dir: Optional[Path | str] = None) -> "WorldData":
        with self._lock:
            if data_dir is not None:
                self.data_dir = Path(data_dir)
            root = Path(self.data_dir)
            loc_file = root / "locations.json"
            if loc_file.is_file():
                payload = json.loads(loc_file.read_text(encoding="utf-8"))
                for item in payload.get("items") or []:
                    name = str(item.get("name") or "")
                    if not name:
                        continue
                    self.locations[name] = MapInfo(
                        name=name,
                        display=str(item.get("display") or ""),
                        type=str(item.get("type") or ""),
                        outdoors=bool(item.get("outdoors")),
                        width=int(item.get("width") or 0),
                        height=int(item.get("height") or 0),
                    )
            for folder in ("maps", "mines"):
                d = root / folder
                if not d.is_dir():
                    continue
                for path in sorted(d.glob("*.json")):
                    self._map_index[path.stem] = path
            fs = root / "fishing_spots.json"
            if fs.is_file():
                self.fishing = dict(json.loads(fs.read_text(encoding="utf-8")).get("locations") or {})
            np_file = root / "npcs_and_pets.json"
            if np_file.is_file():
                self._apply_npc_payload(json.loads(np_file.read_text(encoding="utf-8")))
            wg = root / "world_graph.json"
            if wg.is_file():
                g = json.loads(wg.read_text(encoding="utf-8"))
                self.graph_nodes = list(g.get("nodes") or [])
                self.graph_edges = list(g.get("edges") or [])
            sm = root / "special_maps.json"
            if sm.is_file():
                self.special = json.loads(sm.read_text(encoding="utf-8"))
            fest = root / "festival_snapshot.json"
            if fest.is_file():
                try:
                    self.festival_truth = dict(json.loads(fest.read_text(encoding="utf-8")))
                except Exception:  # noqa: BLE001
                    self.festival_truth = {}
            self._load_observations(root / "npc_snapshots")
            self._build_adjacency()
            self.loaded = True
            return self

    def update_live(self, npc_payload: Optional[Dict[str, Any]] = None, special: Optional[Dict[str, Any]] = None) -> None:
        with self._lock:
            if npc_payload:
                self._apply_npc_payload(npc_payload)
            if special:
                self.special = dict(special)

    def _apply_npc_payload(self, payload: Dict[str, Any]) -> None:
        self.npcs = list(payload.get("npcs") or [])
        self.pets = list(payload.get("pets") or [])
        weather = str(payload.get("weather") or "sun")
        self.live_weather = "rain" if weather in ("rain", "storm", "雷雨") else weather
        try:
            self.live_clock = int(payload.get("time") or self.live_clock)
        except (TypeError, ValueError):
            pass

    def _load_observations(self, folder: Path) -> None:
        """读取多时段真实观测快照：同一位 NPC 在哪个钟点被实际观测到在哪张图。"""
        if not folder.is_dir():
            return
        obs: Dict[str, List[Dict[str, Any]]] = {}
        sched: Dict[str, Dict[int, Dict[str, Any]]] = {}
        for path in sorted(folder.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            clock = int(data.get("time") or 0)
            day = int(data.get("day") or 0)
            weekday = str(data.get("weekday") or "")
            for n in data.get("npcs") or []:
                name = str(n.get("name") or "")
                if not name or not n.get("map"):
                    continue
                obs.setdefault(name, []).append({
                    "clock": clock, "day": day, "weekday": weekday,
                    "map": str(n["map"]), "position": n.get("position"),
                })
                bucket = sched.setdefault(name, {})
                for s in n.get("schedule") or []:
                    t = int(s.get("time") or 0)
                    if s.get("target_map") and t not in bucket:
                        bucket[t] = {"time": t, "target_map": s.get("target_map"),
                                     "target_tile": s.get("target_tile")}
        self.npc_obs = obs
        self.npc_sched_archive = {k: dict(sorted(v.items())) for k, v in sched.items()}

    def npc_observations(self, name: str, clock: Optional[Any] = None, tolerance: int = 90) -> List[Dict[str, Any]]:
        """同一时段（±tolerance 游戏分钟）被真实观测到的地点，按出现次数排序。"""
        rows = list(self.npc_obs.get(name) or [])
        if not rows:
            return []
        now = _resolve_clock(clock if clock is not None else self.live_clock)
        near = [r for r in rows if abs(int(r["clock"]) - now) <= tolerance]
        pool = near or rows
        counts: Dict[str, int] = {}
        for r in pool:
            counts[r["map"]] = counts.get(r["map"], 0) + 1
        out = [{"map": m, "count": c} for m, c in counts.items()]
        out.sort(key=lambda x: -x["count"])
        return out

    def _build_adjacency(self) -> None:
        adj: Dict[str, List[Dict[str, Any]]] = {}
        for e in self.graph_edges:
            src = str(e.get("from") or "")
            dst = str(e.get("to") or "")
            if not src or not dst:
                continue
            adj.setdefault(src, []).append(e)
            adj.setdefault(dst, [])
        # 真实门：地图里的 TouchAction/Action "Warp/TouchAction LockedDoorWarp x y Map open close"
        for name in self.map_names():
            for door in self.tile_warps(name):
                edge = {
                    "from": name, "from_x": door["x"], "from_y": door["y"],
                    "to": door["to"], "from_kind": door["kind"],
                    "open": door["open"], "close": door["close"],
                }
                adj.setdefault(name, []).append(edge)
                adj.setdefault(str(door["to"]), [])
        self._adj = adj

    def tile_warps(self, name: str) -> List[Dict[str, Any]]:
        """真实门/传送 tile（含营业时间），来自地图 tile_properties 的 Warp / LockedDoorWarp。"""
        loc = self.map_payload(name) or {}
        out: List[Dict[str, Any]] = []
        for tp in loc.get("tile_properties") or []:
            props = tp.get("props") or {}
            for key in ("TouchAction", "Action"):
                raw = str(props.get(key) or "")
                m = re.match(r"^(LockedDoorWarp|Warp)\s+(-?\d+)\s+(-?\d+)\s+(\S+)(?:\s+(\d+)\s+(\d+))?", raw)
                if not m:
                    continue
                out.append({
                    "x": int(tp.get("x") or 0), "y": int(tp.get("y") or 0),
                    "kind": m.group(1), "to": m.group(4),
                    "open": int(m.group(5) or 0), "close": int(m.group(6) or 2400),
                })
        return out

    def shop_hours(self, map_name: str) -> Optional[Tuple[int, int]]:
        """营业时间：取所有通向该地点的真实门的开门/关门时间并集包络。"""
        opens, closes = [], []
        for name in self._adj:
            for e in self._adj[name]:
                if str(e.get("to")) == map_name and e.get("open") is not None:
                    opens.append(int(e.get("open") or 0))
                    closes.append(int(e.get("close") or 2400))
        if not opens:
            return None
        return min(opens), max(closes)

    # ---------------- 地图 ----------------
    def map_names(self) -> List[str]:
        return sorted(set(self.locations) | set(self._map_index))

    def has_map(self, name: str) -> bool:
        return name in self.locations or name in self._map_index

    def map_payload(self, name: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            if name in self._maps:
                return self._maps[name]
            path = self._map_index.get(name)
            if path is None and name.startswith("MineShaft"):
                num = "".join(ch for ch in name if ch.isdigit())
                path = self._map_index.get(f"level_{int(num):03d}_0") if num else None
            if path is None or not path.is_file():
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
            loc = data.get("location") if isinstance(data, dict) and "location" in data else data
            self._maps[name] = loc or {}
            return self._maps[name]

    def map_size(self, name: str) -> Tuple[int, int]:
        loc = self.map_payload(name) or {}
        w = int(loc.get("width") or self.locations.get(name, MapInfo("")).width or 0)
        h = int(loc.get("height") or self.locations.get(name, MapInfo("")).height or 0)
        return w, h

    def warps(self, name: str) -> List[Dict[str, Any]]:
        loc = self.map_payload(name) or {}
        return list(loc.get("warps") or [])

    def portal_tiles(self, name: str) -> Dict[Tuple[int, int], Dict[str, Any]]:
        """真实连接点：踩上去会切图的 Warp 格 + 建筑门 + 矿洞梯子/竖井。"""
        out: Dict[Tuple[int, int], Dict[str, Any]] = {}
        loc = self.map_payload(name) or {}
        for row_i, row in enumerate(loc.get("passability") or []):
            for x, cell in enumerate(row or []):
                if isinstance(cell, dict) and cell.get("touch_warp"):
                    out[(x, row_i)] = {"kind": "warp_tile", "to": "", "to_x": -1, "to_y": -1}
        for w in loc.get("warps") or []:
            x, y = int(w.get("x") or 0), int(w.get("y") or 0)
            meta = out.setdefault((x, y), {"kind": "warp", "to": "", "to_x": -1, "to_y": -1})
            meta["to"] = str(w.get("target") or "")
            meta["to_x"] = int(w.get("target_x") or -1)
            meta["to_y"] = int(w.get("target_y") or -1)
        for b in loc.get("buildings") or []:
            ix, iy = int(b.get("door_x") or -1), int(b.get("door_y") or -1)
            if ix >= 0 and iy >= 0 and b.get("indoors"):
                out[(ix, iy)] = {"kind": "building_door", "to": str(b.get("indoors")), "to_x": -1, "to_y": -1}
        for door in self.tile_warps(name):
            meta = out.setdefault((door["x"], door["y"]), {"kind": door["kind"], "to": door["to"], "to_x": -1, "to_y": -1})
            meta["kind"] = door["kind"]
            meta["to"] = door["to"]
            meta["open"] = door["open"]
            meta["close"] = door["close"]
        return out

    def fishing_spots(self, name: str) -> List[Dict[str, Any]]:
        return list(self.fishing.get(name) or [])

    def fishing_maps(self) -> List[str]:
        return sorted(self.fishing, key=lambda m: -len(self.fishing.get(m) or []))

    def crops(self, name: str) -> List[Dict[str, Any]]:
        loc = self.map_payload(name) or {}
        out = []
        for tf in loc.get("terrain_features") or []:
            if str(tf.get("type")) == "HoeDirt" and tf.get("crop"):
                crop = tf["crop"]
                out.append({
                    "x": int(tf.get("x") or 0), "y": int(tf.get("y") or 0),
                    "index": str(crop.get("index") or ""),
                    "ready": bool(crop.get("ready")),
                    "dead": bool(crop.get("dead")),
                    "fully_grown": bool(crop.get("fully_grown")),
                    "phase": int(crop.get("phase") or 0),
                })
        return out

    def dry_soil(self, name: str) -> List[Dict[str, Any]]:
        loc = self.map_payload(name) or {}
        out = []
        for tf in loc.get("terrain_features") or []:
            if str(tf.get("type")) == "HoeDirt":
                state = int(tf.get("state") or 0)
                out.append({"x": int(tf.get("x") or 0), "y": int(tf.get("y") or 0), "watered": state != 0, "has_crop": bool(tf.get("crop"))})
        return out

    def forage(self, name: str) -> List[Dict[str, Any]]:
        """地面可采集物（真实 objects 里 type=Litter/Basic 且 name 不是石头/杂草）。"""
        loc = self.map_payload(name) or {}
        skip = {"stone", "weeds", "twig", "cask", "chest", "item pedestal", "seed spot", "artifact spot"}
        out = []
        for o in loc.get("objects") or []:
            nm = str(o.get("name") or "")
            if nm.lower() in skip:
                continue
            out.append({"x": int(o.get("x") or 0), "y": int(o.get("y") or 0), "id": str(o.get("qualified_id") or o.get("item_id") or ""), "name": nm})
        return out

    # ---- 全图索引（只扫一次，避免每个样本都遍历 238 张图）----
    def crop_index(self) -> Dict[str, List[Dict[str, Any]]]:
        with self._lock:
            if self._crop_index is not None:
                return self._crop_index
            idx: Dict[str, List[Dict[str, Any]]] = {}
            for m in self.map_names():
                try:
                    crops = self.crops(m)
                except Exception:  # noqa: BLE001
                    continue
                if crops:
                    idx[m] = crops
            self._crop_index = idx
            return idx

    def forage_index(self) -> Dict[str, List[Dict[str, Any]]]:
        with self._lock:
            if self._forage_index is not None:
                return self._forage_index
            idx: Dict[str, List[Dict[str, Any]]] = {}
            for m in self.map_names():
                try:
                    items = self.forage(m)
                except Exception:  # noqa: BLE001
                    continue
                if items:
                    idx[m] = items
            self._forage_index = idx
            return idx

    def shipping_bin(self, name: str = "Farm") -> Optional[Dict[str, int]]:
        loc = self.map_payload(name) or {}
        for b in loc.get("buildings") or []:
            if str(b.get("type") or "") == "Shipping Bin":
                return {"x": int(b.get("x") or 0), "y": int(b.get("y") or 0), "width": int(b.get("width") or 0), "height": int(b.get("height") or 0)}
        return None

    def tile_properties(self, name: str, prop: str) -> List[Dict[str, Any]]:
        loc = self.map_payload(name) or {}
        out = []
        for tp in loc.get("tile_properties") or []:
            props = tp.get("props") or {}
            if prop in props:
                out.append({"x": int(tp.get("x") or 0), "y": int(tp.get("y") or 0), "value": str(props.get(prop) or "")})
        return out

    # ---------------- 实体 ----------------
    def npc(self, name: str) -> Optional[Dict[str, Any]]:
        key = (name or "").strip().lower()
        for n in self.npcs:
            if str(n.get("name") or "").lower() == key or str(n.get("display") or "").lower() == key or str(n.get("id") or "").lower() == f"npc:{key}":
                return n
        return None

    def pet(self, name: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if not self.pets:
            return None
        if not name:
            return self.pets[0]
        key = name.strip().lower()
        for p in self.pets:
            if str(p.get("name") or "").lower() == key or str(p.get("display") or "").lower() == key:
                return p
        return None

    def npc_live_map(self, name: str) -> Optional[str]:
        n = self.npc(name)
        return str(n.get("map")) if n and n.get("map") else None

    def npc_schedule(self, name: str) -> List[Dict[str, Any]]:
        n = self.npc(name) or {}
        live = list(n.get("schedule") or [])
        archive = self.npc_sched_archive.get(name) or {}
        if not archive:
            return live
        merged = {int(s.get("time") or 0): s for s in live if s.get("target_map")}
        for t, s in archive.items():
            merged.setdefault(int(t), s)
        return [merged[t] for t in sorted(merged)]

    def npc_candidates(self, name: str, clock: Optional[Any] = None) -> List[Dict[str, Any]]:
        """按真实日程给出「此刻应在哪 → 下一站 → 上一站 → 家」的有序候选，去重。"""
        n = self.npc(name)
        if not n:
            return []
        now = _resolve_clock(clock if clock is not None else self.live_clock)
        sched = [s for s in self.npc_schedule(name) if s.get("target_map")]
        if not sched:
            return []
        sched.sort(key=lambda s: int(s.get("time") or 0))
        current_idx = 0
        for i, s in enumerate(sched):
            if int(s.get("time") or 0) <= now:
                current_idx = i
        order = [current_idx, current_idx + 1, current_idx - 1, 0]
        out: List[Dict[str, Any]] = []
        seen = set()
        # 真实多时段观测：比"下一站/上一站"更贴近"这个钟点通常在哪"
        for obs in self.npc_observations(name, now):
            m = str(obs["map"])
            if m in seen or not self.has_map(m) or m == str((n.get("map") or "")):
                continue
            seen.add(m)
            out.append({
                "map_name": m,
                "area_type": AREA_BY_MAP.get(m, "npc_observed_spot"),
                "target_tile": None,
                "reason": f"{n.get('display') or name} 在相近时段被真实观测到出现在 {m}（{obs['count']} 次）",
                "confidence": round(min(0.85, 0.55 + 0.1 * obs["count"]), 2),
                "scheduled_time": now,
            })
        for rank, idx in enumerate(order):
            if not (0 <= idx < len(sched)):
                continue
            s = sched[idx]
            m = str(s.get("target_map"))
            if m in seen or not self.has_map(m):
                continue
            seen.add(m)
            tile = s.get("target_tile")
            out.append({
                "map_name": m,
                "area_type": AREA_BY_MAP.get(m, "npc_schedule_spot"),
                "target_tile": [int(tile[0]), int(tile[1])] if isinstance(tile, (list, tuple)) and len(tile) == 2 and int(tile[0]) >= 0 else None,
                "reason": f"{n.get('display') or name} 的真实日程 {int(s.get('time') or 0):04d} 在 {m}",
                "confidence": round(max(0.35, 0.88 - rank * 0.18), 2),
                "scheduled_time": int(s.get("time") or 0),
            })
        return out

    def pet_candidates(self, weather: Optional[str] = None) -> List[Dict[str, Any]]:
        """宠物真实归属：当前实时地图优先，其后农舍室内 / 农场庭院（宠物碗所在）。"""
        w = (weather or self.live_weather or "sun").lower()
        pet = self.pet()
        out: List[Dict[str, Any]] = []
        seen = set()

        def push(map_name: str, area: str, reason: str, conf: float) -> None:
            if map_name in seen or not self.has_map(map_name):
                return
            seen.add(map_name)
            out.append({"map_name": map_name, "area_type": area, "reason": reason, "confidence": conf})

        if pet and pet.get("map"):
            push(str(pet["map"]), "pet_live_location", f"实时查询：{pet.get('display') or pet.get('name')} 此刻就在 {pet['map']}", 0.95)
        if "rain" in w:
            push("FarmHouse", "farmhouse_interior", "雨天宠物通常待在农舍室内", 0.8)
            push("Farm", "pet_courtyard", "若屋内没有则去农场庭院宠物碗附近", 0.55)
        else:
            push("Farm", "pet_courtyard", "晴天宠物通常在农场庭院活动", 0.8)
            push("FarmHouse", "farmhouse_interior", "若庭院没有则回农舍室内找", 0.55)
        return out

    def npcs_on_map(self, map_name: str) -> List[Dict[str, Any]]:
        return [n for n in self.npcs if str(n.get("map")) == map_name]

    def pets_on_map(self, map_name: str) -> List[Dict[str, Any]]:
        return [p for p in self.pets if str(p.get("map")) == map_name]

    # ---------------- 跨图 ----------------
    def hops(self, src: str, dst: str) -> int:
        if src == dst:
            return 0
        seen = {src}
        frontier = [(src, 0)]
        while frontier:
            node, d = frontier.pop(0)
            for e in self._adj.get(node, []):
                nxt = str(e.get("to") or "")
                if nxt == dst:
                    return d + 1
                if nxt not in seen:
                    seen.add(nxt)
                    frontier.append((nxt, d + 1))
        return 999

    def route(self, src: str, dst: str, max_hops: int = 8) -> Optional[List[Dict[str, Any]]]:
        """真实跨图最短路径（按 world_graph 的真实 warp 边）。"""
        if src == dst:
            return []
        if not self._adj:
            return None
        best: Optional[List[Dict[str, Any]]] = None
        frontier: List[Tuple[str, List[Dict[str, Any]]]] = [(src, [])]
        visited = {src}
        while frontier:
            node, path = frontier.pop(0)
            if len(path) >= max_hops:
                continue
            for e in self._adj.get(node, []):
                nxt = str(e.get("to") or "")
                step = {
                    "from": node, "to": nxt,
                    "from_x": int(e.get("from_x") if e.get("from_x") is not None else -1),
                    "from_y": int(e.get("from_y") if e.get("from_y") is not None else -1),
                    "kind": str(e.get("kind") or "warp"),
                }
                if nxt == dst:
                    cand = path + [step]
                    if best is None or len(cand) < len(best):
                        best = cand
                    continue
                if nxt not in visited:
                    visited.add(nxt)
                    frontier.append((nxt, path + [step]))
        return best

    def reachable_maps(self, src: str, max_hops: int = 4) -> Dict[str, int]:
        out = {src: 0}
        frontier = [src]
        for d in range(max_hops):
            nxt_frontier = []
            for node in frontier:
                for e in self._adj.get(node, []):
                    m = str(e.get("to") or "")
                    if m and m not in out:
                        out[m] = d + 1
                        nxt_frontier.append(m)
            frontier = nxt_frontier
        return out

    # ---------------- 语义辅助 ----------------
    def area_type(self, map_name: str) -> str:
        return AREA_BY_MAP.get(map_name, "generic_location")

    def shop_maps_present(self) -> List[str]:
        return [m for m in SHOP_MAPS if self.has_map(m)]

    def mine_maps_present(self) -> List[str]:
        return [m for m in MINE_MAPS if self.has_map(m)]

    def known_maps(self) -> List[str]:
        return self.map_names()

    def live_context(self) -> Dict[str, Any]:
        pet = self.pet()
        return {
            "npcs": len(self.npcs),
            "pets": [p.get("name") for p in self.pets],
            "pet_map": (pet or {}).get("map"),
            "weather": self.live_weather,
            "clock": self.live_clock,
            "fishing_maps": len(self.fishing),
        }


_GLOBAL: Optional[WorldData] = None


def get_world_data(data_dir: Optional[Path | str] = None, reload: bool = False) -> WorldData:
    global _GLOBAL
    if _GLOBAL is None or reload:
        _GLOBAL = WorldData(data_dir=Path(data_dir) if data_dir else DEFAULT_DATA_DIR).load()
    return _GLOBAL
