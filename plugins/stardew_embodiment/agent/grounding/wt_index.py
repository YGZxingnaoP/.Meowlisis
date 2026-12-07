# -*- coding: utf-8 -*-
"""WT v2 真实世界紧凑索引 GroundedWorldIndex 与 brief 构建。"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..schemas_v2 import MacroPlanStep
from .wt_schema import _clock_int


class GroundedWorldIndex:
    """真实导出的只读世界索引（locations / maps / fishing_spots / npcs_and_pets / world_graph）。"""

    def __init__(self, world: Any = None, max_reachable: int = 4) -> None:
        self.world = world
        self.max_reachable = max_reachable

    # ---- 兼容旧构造方式（显式传字典） ----
    @classmethod
    def from_dicts(cls, known_maps: Sequence[str], fishing_spots: Dict[str, List[Dict[str, Any]]],
                   npc_live_map: Dict[str, str], npc_schedules: Dict[str, List[Dict[str, Any]]],
                   pet_candidates: Optional[List[Dict[str, Any]]] = None) -> "GroundedWorldIndex":
        obj = cls(world=None)
        obj.known_maps = list(known_maps)
        obj.fishing = dict(fishing_spots)
        obj.npc_live = dict(npc_live_map)
        obj.npc_sched = dict(npc_schedules)
        obj.pet_cands = list(pet_candidates or [])
        return obj

    # ---- 真实数据驱动 ----
    def _w(self) -> Any:
        if self.world is None:
            from ..world_data import get_world_data
            self.world = get_world_data()
        return self.world

    def known_maps(self) -> List[str]:
        if self.world is not None:
            return self._w().known_maps()
        return list(getattr(self, "known_maps", []))

    def reachable(self, current_map: str) -> Dict[str, int]:
        if self.world is not None:
            return self._w().reachable_maps(current_map, self.max_reachable)
        return {m: 1 for m in self.known_maps()}

    def fishing_spots(self) -> Dict[str, List[Dict[str, Any]]]:
        if self.world is not None:
            return self._w().fishing
        return dict(getattr(self, "fishing", {}))

    def npc_live_map(self, name: str) -> Optional[str]:
        if self.world is not None:
            return self._w().npc_live_map(name)
        return getattr(self, "npc_live", {}).get(name)

    def npc_candidates(self, name: str, clock: Any) -> List[Dict[str, Any]]:
        if self.world is not None:
            return self._w().npc_candidates(name, clock)
        return list(getattr(self, "npc_sched", {}).get(name) or [])

    def pet_candidates(self, weather: str) -> List[Dict[str, Any]]:
        if self.world is not None:
            return self._w().pet_candidates(weather)
        return list(getattr(self, "pet_cands", []))

    def pet_live(self) -> Optional[Dict[str, Any]]:
        if self.world is not None:
            return self._w().pet()
        return None

    def area_type(self, map_name: str) -> str:
        if self.world is not None:
            return self._w().area_type(map_name)
        return "generic_location"

    def map_size(self, map_name: str) -> Optional[Tuple[int, int]]:
        if self.world is None:
            return None
        try:
            w, h = self._w().map_size(map_name)
            return (w, h) if w > 0 and h > 0 else None
        except Exception:  # noqa: BLE001
            return None

    # ---------------- 紧凑索引 ----------------
    def build_brief_for_step(
        self, step: MacroPlanStep, current_map: str, weather: str,
        clock: Any = 600, target_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """按小计划语义动态检索紧凑真实候选，控制在 ~700 tokens 内适配 1.7B 推理。"""
        hint = step.target_hint
        kind = str(hint.kind or "")
        name = (hint.name or target_name or "").strip()
        reach = self.reachable(current_map) if current_map else {}
        hops = lambda m: int(reach.get(m, 99))  # noqa: E731

        brief: Dict[str, Any] = {
            "current_map": current_map,
            "weather": weather,
            "clock": _clock_int(clock),
            "reachable_maps": {m: h for m, h in sorted(reach.items(), key=lambda kv: kv[1])[:24]},
        }

        def add_candidates(key: str, items: Sequence[Dict[str, Any]], limit: int = 5) -> None:
            out = []
            for c in items:
                if not c.get("map_name") or str(c.get("map_name")) not in set(reach) | {current_map}:
                    continue
                item = {
                    "map_name": str(c.get("map_name")),
                    "area_type": str(c.get("area_type") or self.area_type(str(c.get("map_name")))),
                    "target_tile": c.get("target_tile"),
                    "reason": str(c.get("reason") or ""),
                    "confidence": float(c.get("confidence") or 0.5),
                    "hops": hops(str(c.get("map_name"))),
                }
                for extra_key in ("open", "close"):
                    if c.get(extra_key) is not None:
                        item[extra_key] = c[extra_key]
                out.append(item)
            brief[key] = out[:limit]

        if kind == "water_shore":
            spots = self.fishing_spots()
            ordered = sorted((m for m in spots if spots.get(m)), key=hops)[:5]
            w = self._w() if self.world is not None else None

            def _entry(map_name: str):
                """该图真实连接点（跨图落地近似点），用于把钓点按「进场后最近」排序。"""
                if w is None:
                    return None
                try:
                    ports = sorted((w.portal_tiles(map_name) or {}).keys())
                except Exception:  # noqa: BLE001
                    return None
                if not ports:
                    return None
                return [int(ports[0][0]), int(ports[0][1])]

            def _rank(map_name: str, s: Dict[str, Any]):
                stand = s.get("stand") or []
                if len(stand) != 2:
                    return (9e9,)
                ref = _entry(map_name) if map_name != current_map else _entry(map_name)
                if ref is None:
                    # 没有入口信息时至少保证「开阔度优先」，不再盲取导出顺序第一个
                    return (0, -int(s.get("clear") or 1))
                d = abs(int(stand[0]) - ref[0]) + abs(int(stand[1]) - ref[1])
                return (d, -int(s.get("clear") or 1))

            brief["fishing_spots"] = {
                m: [
                    {"stand": list(s.get("stand") or []), "dir": int(s.get("dir") or 2), "clear": int(s.get("clear") or 1)}
                    for s in sorted((spots.get(m) or []), key=lambda s, mm=m: _rank(mm, s))[:3]
                ]
                for m in ordered
            }
            brief["fishing_maps"] = ordered

        elif kind in ("npc", "pet", "animal"):
            live = None
            if kind == "npc" and name:
                m = self.npc_live_map(name)
                if m:
                    live = {"name": name, "map_name": m}
            elif kind in ("pet", "animal"):
                pet = self.pet_live()
                if pet:
                    live = {
                        "name": pet.get("name"),
                        "display": pet.get("display"),
                        "map_name": pet.get("map"),
                        "position": pet.get("position"),
                    }
            brief["entity_live_location"] = live
            if kind == "npc" and name:
                add_candidates("npc_schedule_candidates", self.npc_candidates(name, clock))
            else:
                add_candidates("pet_candidates", self.pet_candidates(weather))

        elif kind == "mine":
            w = self._w() if self.world is not None else None
            entrance = []
            if w is not None:
                for m in w.mine_maps_present():
                    entrance.append({"map_name": m, "area_type": w.area_type(m), "reason": "真实矿洞入口地点", "confidence": 0.9})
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
            w = self._w() if self.world is not None else None
            shops = []
            # 店主：用真实 NPC 的静态位置当「柜台锚点」，避免进店后不知道往哪走
            keepers = {
                "SeedShop": ("Pierre",), "AnimalShop": ("Marnie",), "Blacksmith": ("Clint",),
                "FishShop": ("Willy",), "Saloon": ("Gus",), "Hospital": ("Harvey",),
                "ScienceHouse": ("Robin",), "Oasis": ("Sandy",), "Sewer": ("Krobus",),
                "AdventureGuild": ("Marlon",), "JojaMart": ("Morris",),
            }
            if w is not None:
                for m in w.shop_maps_present():
                    hours = w.shop_hours(m) or (0, 2400)
                    anchor = None
                    names = keepers.get(m) or ()
                    for nm in names:
                        node = w.npc(nm) if hasattr(w, "npc") else None
                        pos = (node or {}).get("position") or []
                        if len(pos) == 2:
                            anchor = [int(pos[0]), int(pos[1])]
                            break
                    shops.append({"map_name": m, "area_type": w.area_type(m),
                                  "target_tile": anchor,
                                  "reason": f"{m} 真实商店地点（{hours[0]:04d}-{hours[1]:04d} 开门）"
                                            + ("" if anchor else "（店主位置未知，到店后由主 LLM 决定靠近哪）"),
                                  "confidence": 0.8, "open": hours[0], "close": hours[1]})
            add_candidates("shops", shops, limit=5)

        elif kind in ("crop", "forage"):
            w = self._w() if self.world is not None else None
            areas: List[Dict[str, Any]] = []
            if w is not None:
                index = w.crop_index() if kind == "crop" else w.forage_index()
                for m, items in index.items():
                    if kind == "crop":
                        tiles = [[c["x"], c["y"]] for c in items if c["ready"]]
                    else:
                        tiles = [[c["x"], c["y"]] for c in items]
                    if tiles:
                        areas.append({
                            "map_name": m, "area_type": w.area_type(m),
                            "target_tile": tiles[0],
                            "reason": f"{m} 真实{'成熟作物' if kind == 'crop' else '地面采集物'} {len(tiles)} 处",
                            "confidence": 0.8,
                        })
            areas.sort(key=lambda a: hops(str(a["map_name"])))
            add_candidates("crop_maps" if kind == "crop" else "forage_maps", areas, limit=4)

        elif kind == "home":
            home = "FarmHouse"
            brief["home"] = {"map_name": home, "area_type": "farmhouse_interior", "hops": hops(home)}

        elif kind == "festival":
            w = self._w() if self.world is not None else None
            special = getattr(w, "special", {}) if w is not None else {}
            truth = getattr(w, "festival_truth", {}) if w is not None else {}
            brief["festival"] = {
                "is_festival": bool(truth.get("is_festival")) or bool(special.get("is_festival") and truth.get("map_name")),
                "festival_id": str(truth.get("festival_id") or special.get("festival_id") or ""),
                # 节日地图只能来自"节日当时"的真实快照，绝不用普通快照里的 current_map 冒充
                "map_name": str(truth.get("map_name") or ""),
                "festival_day": truth.get("day"),
            }

        return brief
