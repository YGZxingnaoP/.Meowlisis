"""WT v3 真实世界紧凑索引：把 datasets/real_world 变成 brief 候选（只读）。"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

from ..schemas_v2 import MacroPlanStep
from .wt_schema import _clock_int

RESOURCE_NAMES: Dict[str, Tuple[str, ...]] = {
    "rock": ("Stone", "Clay", "Copper Node", "Iron Node", "Gold Node", "Coal"),
    "debris": ("Weeds", "Twig"),
}

class GroundedWorldIndex:
    """真实导出的只读世界索引（locations / maps / fishing_spots / npcs_and_pets / world_graph）。"""

    def __init__(self, world: Any = None, max_reachable: int = 4) -> None:
        self.world = world
        self.max_reachable = max_reachable
        self._object_cache: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}

    def _w(self) -> Any:
        if self.world is None:
            raise RuntimeError("GroundedWorldIndex 未注入 WorldData：禁止隐式加载全局单例")
        return self.world

    def known_maps(self) -> List[str]:
        """返回真实存在的地图名列表。"""
        return list(self._w().known_maps())

    def reachable(self, current_map: str) -> Dict[str, int]:
        """返回当前地图在 max_reachable 跳内的可达地图与跳数。"""
        return dict(self._w().reachable_maps(current_map, self.max_reachable))

    def fishing_spots(self) -> Dict[str, List[Dict[str, Any]]]:
        """返回真实可抛竿站位表。"""
        return self._w().fishing

    def npc_live_map(self, name: str) -> Optional[str]:
        """返回 NPC 实时所在地图。"""
        return self._w().npc_live_map(name)

    def npc_candidates(self, name: str, clock: Any) -> List[Dict[str, Any]]:
        """按真实日程返回 NPC 候选地点。"""
        return self._w().npc_candidates(name, clock)

    def pet_candidates(self, weather: str) -> List[Dict[str, Any]]:
        """按天气返回宠物可能出现的候选地点。"""
        return self._w().pet_candidates(weather)

    def pet_live(self) -> Optional[Dict[str, Any]]:
        """返回宠物实时归属。"""
        return self._w().pet()

    def area_type(self, map_name: str) -> str:
        """返回地图的区域类型标签。"""
        return self._w().area_type(map_name)

    def map_size(self, map_name: str) -> Optional[Tuple[int, int]]:
        """返回地图真实宽高，未知返回 None。"""
        w, h = self._w().map_size(map_name)
        if w <= 0 or h <= 0:
            return None
        return (w, h)

    def shipping_bin_tile(self, map_name: str = "Farm") -> Optional[Tuple[int, int]]:
        """返回发货箱真实坐标。"""
        bin_info = self._w().shipping_bin(map_name)
        if not bin_info:
            return None
        return (int(bin_info["x"]), int(bin_info["y"]))

    def _map_objects(self, map_name: str) -> Dict[str, List[Dict[str, Any]]]:
        """返回该图 {trees, rocks, debris, chests, machines, tvs} 的真实坐标。"""
        if map_name in self._object_cache:
            return self._object_cache[map_name]
        payload = self._w().map_payload(map_name) or {}
        trees: List[Dict[str, Any]] = []
        rocks: List[Dict[str, Any]] = []
        debris: List[Dict[str, Any]] = []
        chests: List[Dict[str, Any]] = []
        machines: List[Dict[str, Any]] = []
        tvs: List[Dict[str, Any]] = []
        from ..tasks.machine_task import MACHINE_NAMES

        for tf in payload.get("terrain_features") or []:
            if str(tf.get("type") or "") == "Tree":
                trees.append({"x": int(tf.get("x") or 0), "y": int(tf.get("y") or 0)})
            elif str(tf.get("type") or "") == "Grass" and int(tf.get("weeds") or 0) > 0:
                debris.append({"x": int(tf.get("x") or 0), "y": int(tf.get("y") or 0)})
        for obj in payload.get("objects") or []:
            name = str(obj.get("name") or "")
            tile = {"x": int(obj.get("x") or 0), "y": int(obj.get("y") or 0)}
            if name == "Chest":
                chests.append(tile)
            elif name in MACHINE_NAMES:
                machines.append(dict(tile, name=name))
            elif name in RESOURCE_NAMES["rock"]:
                rocks.append(tile)
            elif name in RESOURCE_NAMES["debris"]:
                debris.append(tile)
        for furn in payload.get("furniture") or []:
            name = str(furn.get("name") or "")
            if "TV" in name.upper():
                tvs.append({"x": int(furn.get("x") or 0), "y": int(furn.get("y") or 0), "name": name})
        out = {"trees": trees, "rocks": rocks, "debris": debris,
               "chests": chests, "machines": machines, "tvs": tvs}
        self._object_cache[map_name] = out
        return out

    def _resource_candidates(self, kind: str, current_map: str, reach: Dict[str, int]) -> List[Dict[str, Any]]:
        """按动作族挑选真实资源点候选。"""
        key = {"tree": "trees", "rock": "rocks", "debris": "debris"}[kind]
        label = {"trees": "树木", "rocks": "石块", "debris": "杂草树枝"}[key]
        maps = [current_map] + [m for m in sorted(reach, key=reach.get) if m != current_map]
        out: List[Dict[str, Any]] = []
        for m in maps[:6]:
            payload = self._w().map_payload(m)
            if payload is None:
                continue
            tiles = self._map_objects(m)[key]
            if not tiles:
                continue
            out.append({
                "map_name": m,
                "area_type": "resource_area",
                "target_tile": [tiles[0]["x"], tiles[0]["y"]],
                "reason": f"{m} 真实{label} {len(tiles)} 处",
                "confidence": 0.85 if m == current_map else 0.7,
            })
        return out

    def build_brief_for_step(
        self, step: MacroPlanStep, current_map: str, weather: str,
        clock: Any = 600, target_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """按小计划语义检索真实候选，控制 ~700 tokens 适配 1.7B 推理。"""
        hint = step.target_hint
        kind = str(hint.kind or "")
        name = (hint.name or target_name or "").strip()
        reach = self.reachable(current_map) if current_map else {}
        inf = math.inf

        def hops(m: str) -> float:
            return reach.get(m, inf)

        brief: Dict[str, Any] = {
            "current_map": current_map,
            "weather": weather,
            "clock": _clock_int(clock),
            "reachable_maps": {m: h for m, h in sorted(reach.items(), key=lambda kv: kv[1])},
        }

        def add_candidates(key: str, items: List[Dict[str, Any]], limit: int = 5) -> None:
            out = []
            for c in items:
                map_name = str(c.get("map_name") or "")
                if not map_name or map_name not in reach and map_name != current_map:
                    continue
                out.append({
                    "map_name": map_name,
                    "area_type": str(c.get("area_type") or self.area_type(map_name)),
                    "target_tile": c.get("target_tile"),
                    "reason": str(c.get("reason") or ""),
                    "confidence": float(c["confidence"]) if c.get("confidence") is not None else 0.5,
                    "hops": reach.get(map_name, 0),
                })
            brief[key] = out[:limit]

        if kind in ("tree", "rock", "debris"):
            add_candidates("resource_candidates", self._resource_candidates(kind, current_map, reach), limit=5)

        elif kind == "water_shore":
            spots = self.fishing_spots()
            ordered = [m for m in sorted((m for m in spots if spots.get(m)), key=hops)
                       if m in reach or m == current_map][:5]

            def _entry(map_name: str):
                ports = sorted((self._w().portal_tiles(map_name) or {}).keys())
                return [int(ports[0][0]), int(ports[0][1])] if ports else None

            def _rank(map_name: str, s: Dict[str, Any]):
                stand = s.get("stand") or []
                if len(stand) != 2:
                    return (inf,)
                ref = _entry(map_name)
                if ref is None:
                    return (0, -int(s.get("clear") or 1))
                d = abs(int(stand[0]) - ref[0]) + abs(int(stand[1]) - ref[1])
                return (d, -int(s.get("clear") or 1))

            brief["fishing_spots"] = {
                m: [
                    {"stand": list(s["stand"]), "dir": int(s["dir"]), "clear": int(s["clear"])}
                    for s in sorted((spots.get(m) or []), key=lambda s, mm=m: _rank(mm, s))[:3]
                    if isinstance(s.get("stand"), list) and len(s["stand"]) == 2
                ]
                for m in ordered
            }
            brief["fishing_maps"] = ordered

        elif kind == "water_source":
            spots = self.fishing_spots()
            ordered = [m for m in sorted((m for m in spots if spots.get(m)), key=hops)
                       if m in reach or m == current_map][:4]
            brief["water_sources"] = [
                {"map_name": m, "area_type": "water_shore",
                 "target_tile": list((spots[m][0].get("stand") or [])),
                 "reason": f"{m} 真实水边（可灌水壶）", "confidence": 0.8}
                for m in ordered if len((spots[m][0].get("stand") or [])) == 2
            ]
        elif kind in ("npc", "pet", "animal"):
            live = None
            if kind == "npc" and name:
                m = self.npc_live_map(name)
                if m:
                    live = {"name": name, "map_name": m}
            elif kind in ("pet", "animal"):
                pet = self.pet_live()
                if pet:
                    live = {"name": pet.get("name"), "display": pet.get("display"),
                            "map_name": pet.get("map"), "position": pet.get("position")}
            brief["entity_live_location"] = live
            if kind == "npc" and name:
                add_candidates("npc_schedule_candidates", self.npc_candidates(name, clock))
            else:
                add_candidates("pet_candidates", self.pet_candidates(weather))

        elif kind == "mine":
            w = self._w()
            entrance = []
            for m in w.mine_maps_present():
                entrance.append({"map_name": m, "area_type": w.area_type(m),
                                 "reason": "真实矿洞入口地点", "confidence": 0.9})
            mountain = w.portal_tiles("Mountain") if w.has_map("Mountain") else {}
            for (x, y), meta in mountain.items():
                if str(meta.get("to")) in ("Mine", "SkullCave"):
                    entrance.append({
                        "map_name": str(meta.get("to")), "area_type": "mine_entrance",
                        "target_tile": [int(meta.get("to_x")), int(meta.get("to_y"))],
                        "reason": f"Mountain ({x},{y}) 的真实矿洞入口", "confidence": 0.95,
                    })
            add_candidates("mine_entrances", entrance, limit=4)

        elif kind == "shop":
            w = self._w()
            shops = []
            keepers = {
                "SeedShop": ("Pierre",), "AnimalShop": ("Marnie",), "Blacksmith": ("Clint",),
                "FishShop": ("Willy",), "Saloon": ("Gus",), "Hospital": ("Harvey",),
                "ScienceHouse": ("Robin",), "Oasis": ("Sandy",), "Sewer": ("Krobus",),
                "AdventureGuild": ("Marlon",), "JojaMart": ("Morris",),
            }
            for m in w.shop_maps_present():
                hours = w.shop_hours(m) or (0, 2400)
                anchor = None
                for nm in keepers.get(m) or ():
                    node = w.npc(nm)
                    pos = (node or {}).get("position") or []
                    if len(pos) == 2:
                        anchor = [int(pos[0]), int(pos[1])]
                        break
                shops.append({"map_name": m, "area_type": w.area_type(m), "target_tile": anchor,
                              "reason": f"{m} 真实商店地点（{hours[0]:04d}-{hours[1]:04d} 开门）",
                              "confidence": 0.8})
            add_candidates("shops", shops, limit=5)

        elif kind in ("crop", "forage"):
            w = self._w()
            areas: List[Dict[str, Any]] = []
            index = w.crop_index() if kind == "crop" else w.forage_index()
            for m, items in index.items():
                if kind == "crop":
                    tiles = [[c["x"], c["y"]] for c in items if c["ready"]]
                else:
                    tiles = [[c["x"], c["y"]] for c in items]
                if tiles:
                    areas.append({
                        "map_name": m, "area_type": w.area_type(m), "target_tile": tiles[0],
                        "reason": f"{m} 真实{'成熟作物' if kind == 'crop' else '地面采集物'} {len(tiles)} 处",
                        "confidence": 0.8,
                    })
            areas.sort(key=lambda a: hops(str(a["map_name"])))
            add_candidates("crop_maps" if kind == "crop" else "forage_maps", areas, limit=4)

        elif kind == "shipping_bin":
            w = self._w()
            bin_info = w.shipping_bin("Farm") if w.has_map("Farm") and ("Farm" in reach or current_map == "Farm") else None
            brief["shipping_bins"] = ([{
                "map_name": "Farm", "area_type": "shipping_bin",
                "target_tile": [int(bin_info["x"]), int(bin_info["y"])],
                "reason": "Farm 真实发货箱", "confidence": 0.95,
            }] if bin_info else [])

        elif kind == "chest":
            tiles = self._map_objects(current_map)["chests"]
            brief["chests"] = ([{
                "map_name": current_map, "area_type": "chest",
                "target_tile": [tiles[0]["x"], tiles[0]["y"]],
                "reason": f"{current_map} 真实箱子 {len(tiles)} 个", "confidence": 0.9,
            }] if tiles else [])

        elif kind in ("machine", "tv"):
            key = "machines" if kind == "machine" else "tvs"
            tiles = self._map_objects(current_map)[key]
            brief["interactables"] = [
                {"map_name": current_map, "area_type": kind,
                 "target_tile": [t["x"], t["y"]],
                 "reason": f"{current_map} 真实{kind} {t.get('name') or ''}".strip(),
                 "confidence": 0.85}
                for t in tiles[:5]
            ]

        elif kind == "home":
            w = self._w()
            home = "FarmHouse" if w.has_map("FarmHouse") else ""
            brief["home"] = {"map_name": home, "area_type": "farmhouse_interior"} if home else {}

        elif kind == "festival":
            w = self._w()
            truth = getattr(w, "festival_truth", {}) or {}
            special = getattr(w, "special", {}) or {}
            brief["festival"] = {
                "is_festival": bool(truth.get("is_festival")) or bool(special.get("is_festival") and truth.get("map_name")),
                "festival_id": str(truth.get("festival_id") or special.get("festival_id") or ""),
                "map_name": str(truth.get("map_name") or ""),
                "festival_day": truth.get("day"),
            }

        return brief
