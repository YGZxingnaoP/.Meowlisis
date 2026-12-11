"""真实世界索引：载入、地图/传送门、岸边、跨图图与基础语义辅助（WorldData mixin）。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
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
    "ScienceHouse": "shop_carpenter",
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
    "SeedShop", "Blacksmith", "FishShop", "AnimalShop", "ScienceHouse",
    "Saloon", "JojaMart", "Hospital", "AdventureGuild", "ArchaeologyHouse",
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

class WorldIndexMixin:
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
                except Exception:
                    self.festival_truth = {}
            self._load_observations(root / "npc_snapshots")
            self._build_adjacency()
            self.loaded = True
            return self

    def map_names(self) -> List[str]:
        return sorted(set(self.locations) | set(self._map_index))

    def has_map(self, name: str) -> bool:
        return name in self.locations or name in self._map_index

    def map_payload(self, name: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            if name in self._maps:
                return self._maps[name]
            path = self._map_index.get(name)
            if path is None and (name.startswith("MineShaft") or name.startswith("UndergroundMine")):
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
            # 新版导出是绝对格；旧 datasets 是相对建筑原点的偏移，这里兼容两种
            bx, by = int(b.get("x") or 0), int(b.get("y") or 0)
            if bx and by and (ix < bx or iy < by):
                ix, iy = bx + ix, by + iy
            if ix >= 0 and iy >= 0 and b.get("indoors"):
                out[(ix, iy)] = {"kind": "building_door", "to": str(b.get("indoors")), "to_x": -1, "to_y": -1}
        for door in self.tile_warps(name):
            meta = out.setdefault((door["x"], door["y"]), {"kind": door["kind"], "to": door["to"], "to_x": -1, "to_y": -1})
            meta["kind"] = door["kind"]
            meta["to"] = door["to"]
            meta["open"] = door["open"]
            meta["close"] = door["close"]
        return out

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

    def fishing_spots(self, name: str) -> List[Dict[str, Any]]:
        return list(self.fishing.get(name) or [])

    def fishing_maps(self) -> List[str]:
        return sorted(self.fishing, key=lambda m: -len(self.fishing.get(m) or []))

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

    def _build_adjacency(self) -> None:
        adj: Dict[str, List[Dict[str, Any]]] = {}

        def npc_only_edge(src: str, dst: str, x: Any, y: Any) -> bool:
            """BusStop (22,8) → Desert 是 NPC 专用入口，玩家未修巴士时不能当可达边。"""
            try:
                return src == "BusStop" and dst == "Desert" and int(x) == 22 and int(y) == 8
            except (TypeError, ValueError):
                return False

        for e in self.graph_edges:
            src = str(e.get("from") or "")
            dst = str(e.get("to") or "")
            if not src or not dst:
                continue
            fx = e.get("from_x")
            fy = e.get("from_y")
            if fx is None:
                fx = e.get("x")
            if fy is None:
                fy = e.get("y")
            if npc_only_edge(src, dst, fx, fy):
                continue
            adj.setdefault(src, []).append(e)
            adj.setdefault(dst, [])
        for name in self.map_names():
            for door in self.tile_warps(name):
                if npc_only_edge(name, str(door["to"]), door["x"], door["y"]):
                    continue
                edge = {
                    "from": name, "from_x": door["x"], "from_y": door["y"],
                    "to": door["to"], "from_kind": door["kind"],
                    "open": door["open"], "close": door["close"],
                }
                adj.setdefault(name, []).append(edge)
                adj.setdefault(str(door["to"]), [])
        self._adj = adj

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
