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

SHOP_COUNTER_SPECS: Dict[str, Tuple[Tuple[str, str, str], ...]] = {
    "SeedShop": (
        ("general", "Buy General", "皮埃尔杂货店种子/商品柜台"),
        ("backpack", "BuyBackpack", "皮埃尔杂货店背包升级柜台"),
    ),
    "Blacksmith": (("general", "Blacksmith", "克林特铁匠铺柜台"),),
    "FishShop": (("general", "Buy Fish", "威利鱼店柜台"),),
    "AnimalShop": (("general", "AnimalShop", "玛妮牧场柜台"),),
    "ScienceHouse": (("general", "Carpenter", "罗宾木匠店柜台"),),
    "Saloon": (("general", "Saloon", "格斯酒吧柜台"),),
    "Hospital": (("general", "HospitalShop", "哈维诊所柜台"),),
    "AdventureGuild": (("general", "AdventureShop", "探险家公会柜台"),),
    "JojaMart": (("general", "JojaShop", "Joja 超市柜台"),),
}

DEFAULT_SHOP_HOURS: Dict[str, Tuple[int, int]] = {
    "SeedShop": (900, 1700),
    "Blacksmith": (900, 1600),
    "FishShop": (900, 1700),
    "AnimalShop": (900, 1600),
    "ScienceHouse": (900, 1700),
    "Saloon": (1200, 2400),
    "Hospital": (900, 1500),
    "AdventureGuild": (1400, 2200),
    "JojaMart": (900, 2300),
}

class GroundedWorldIndex:
    """真实导出的只读世界索引（locations / maps / fishing_spots / npcs_and_pets / world_graph）。"""

    def __init__(self, world: Any = None, max_reachable: int = 4) -> None:
        self.world = world
        self.max_reachable = max_reachable
        self._object_cache: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
        self._shop_cache: Dict[str, List[Dict[str, Any]]] = {}
        self._reach_cache: Dict[str, Dict[str, int]] = {}
        self._fishing_top_cache: Dict[str, List[Dict[str, Any]]] = {}

    def _w(self) -> Any:
        if self.world is None:
            raise RuntimeError("GroundedWorldIndex 未注入 WorldData：禁止隐式加载全局单例")
        return self.world

    def invalidate(self) -> None:
        """联机热同步后清空按地图缓存的候选表（队友会随时建屋/放箱/收菜）。"""
        self._object_cache.clear()
        self._shop_cache.clear()
        self._reach_cache.clear()
        self._fishing_top_cache.clear()

    def known_maps(self) -> List[str]:
        """返回真实存在的地图名列表。"""
        return list(self._w().known_maps())

    def reachable(self, current_map: str) -> Dict[str, int]:
        """返回当前地图在 max_reachable 跳内的可达地图与跳数。"""
        if current_map not in self._reach_cache:
            self._reach_cache[current_map] = dict(self._w().reachable_maps(current_map, self.max_reachable))
        return dict(self._reach_cache[current_map])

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

    def shop_hours(self, map_name: str) -> Tuple[int, int]:
        hours = self._w().shop_hours(map_name)
        if hours and hours != (0, 2400):
            return int(hours[0]), int(hours[1])
        return DEFAULT_SHOP_HOURS.get(map_name, (900, 1700))

    def shop_counters(self, map_name: str) -> List[Dict[str, Any]]:
        if map_name in self._shop_cache:
            return [dict(c) for c in self._shop_cache[map_name]]
        specs = SHOP_COUNTER_SPECS.get(map_name) or ()
        payload = self._w().map_payload(map_name) or {}
        tiles = payload.get("tile_properties") or []
        out: List[Dict[str, Any]] = []
        for counter_key, action_name, label in specs:
            target = action_name.lower()
            found = None
            for t in tiles:
                props = t.get("props") or {}
                val = str(props.get("Action") or props.get("TouchAction") or "").strip().lower()
                if val == target:
                    try:
                        found = [int(t.get("x")), int(t.get("y"))]
                        break
                    except (TypeError, ValueError):
                        continue
            if found is not None:
                out.append({
                    "map_name": map_name,
                    "counter": counter_key,
                    "action": action_name,
                    "label": label,
                    "target_tile": found,
                })
        self._shop_cache[map_name] = out
        return [dict(c) for c in out]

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
                # growthStage == 0 是刚掉进土里的树种子，斧头砍不了（Mod 会报“空地”），跳过
                if "growth" in tf:
                    try:
                        if int(tf.get("growth") or 0) <= 0:
                            continue
                    except (TypeError, ValueError):
                        pass
                trees.append({"x": int(tf.get("x") or 0), "y": int(tf.get("y") or 0)})
            elif str(tf.get("type") or "") == "Grass" and int(tf.get("weeds") or 0) > 0:
                debris.append({"x": int(tf.get("x") or 0), "y": int(tf.get("y") or 0)})
        for obj in payload.get("objects") or []:
            name = str(obj.get("name") or "")
            tile = {"x": int(obj.get("x") or 0), "y": int(obj.get("y") or 0)}
            low = name.lower()
            if "chest" in low and "gift" not in low:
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

    def _resource_candidates(
        self, kind: str, current_map: str, reach: Dict[str, int],
        player_pos: Optional[Tuple[int, int]] = None,
    ) -> List[Dict[str, Any]]:
        """按动作族挑选真实资源点候选；当前地图优先返回离玩家最近的格，避免死磕角落不可达点。"""
        key = {"tree": "trees", "rock": "rocks", "debris": "debris"}[kind]
        label = {"trees": "树木", "rocks": "石块", "debris": "杂草树枝"}[key]
        maps = [current_map] + [m for m in sorted(reach, key=reach.get) if m != current_map]
        out: List[Dict[str, Any]] = []
        for m in maps[:6]:
            payload = self._w().map_payload(m)
            if payload is None:
                continue
            tiles = list(self._map_objects(m)[key])
            if not tiles:
                continue
            if m == current_map and player_pos is not None:
                px, py = int(player_pos[0]), int(player_pos[1])
                tiles.sort(key=lambda t: abs(int(t["x"]) - px) + abs(int(t["y"]) - py))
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
        player_pos: Optional[Tuple[int, int]] = None,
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
                item = {
                    "map_name": map_name,
                    "area_type": str(c.get("area_type") or self.area_type(map_name)),
                    "target_tile": c.get("target_tile"),
                    "reason": str(c.get("reason") or ""),
                    "confidence": float(c["confidence"]) if c.get("confidence") is not None else 0.5,
                    "hops": reach.get(map_name, 0),
                }
                for extra_k in ("counter", "open_hours", "is_open"):
                    if extra_k in c:
                        item[extra_k] = c[extra_k]
                out.append(item)
            brief[key] = out[:limit]

        if kind in ("tree", "rock", "debris"):
            add_candidates("resource_candidates",
                           self._resource_candidates(kind, current_map, reach, player_pos=player_pos),
                           limit=5)

        elif kind == "water_shore":
            spots = self.fishing_spots()
            ordered = [m for m in sorted((m for m in spots if spots.get(m)), key=hops)
                       if m in reach or m == current_map][:5]
            fspots: Dict[str, List[Dict[str, Any]]] = {}
            for m in ordered:
                top3 = self._fishing_top_cache.get(m)
                if top3 is None:
                    ports = sorted((self._w().portal_tiles(m) or {}).keys())
                    ref = [int(ports[0][0]), int(ports[0][1])] if ports else None

                    def _rank(s: Dict[str, Any]):
                        stand = s.get("stand") or []
                        if len(stand) != 2:
                            return (inf,)
                        if ref is None:
                            return (0, -int(s.get("clear") or 1))
                        return (abs(int(stand[0]) - ref[0]) + abs(int(stand[1]) - ref[1]), -int(s.get("clear") or 1))

                    top3 = [
                        {"stand": list(s["stand"]), "dir": int(s["dir"]), "clear": int(s["clear"])}
                        for s in sorted((spots.get(m) or []), key=_rank)[:3]
                        if isinstance(s.get("stand"), list) and len(s["stand"]) == 2
                    ]
                    self._fishing_top_cache[m] = top3
                fspots[m] = [dict(x) for x in top3]
            brief["fishing_spots"] = fspots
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
            if current_map.startswith(("UndergroundMine", "MineShaft")):
                entrance.append({"map_name": current_map, "area_type": "mine_interior",
                                 "reason": "当前已在地下矿层，继续下潜", "confidence": 0.95})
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
            now_clk = _clock_int(clock)
            shops = []
            shop_maps = []
            for m in SHOP_COUNTER_SPECS:
                if not w.has_map(m):
                    continue
                d = 0 if m == current_map else w.hops(current_map, m)
                if d <= 6:
                    shop_maps.append((d, m))
            shop_maps.sort()
            for d, m in shop_maps:
                hours = self.shop_hours(m)
                is_open = hours[0] <= now_clk < hours[1]
                for c in self.shop_counters(m):
                    shops.append({
                        "map_name": m,
                        "area_type": "shop_backpack" if c["counter"] == "backpack" else w.area_type(m),
                        "target_tile": c["target_tile"],
                        "counter": c["counter"],
                        "open_hours": [hours[0], hours[1]],
                        "is_open": is_open,
                        "hops": d,
                        "reason": f"{c['label']}（{hours[0]:04d}-{hours[1]:04d}{'营业中' if is_open else '未营业'}）",
                        "confidence": 0.9 if is_open else 0.4,
                    })
            brief["shops"] = shops[:10]

        elif kind in ("crop", "forage"):
            w = self._w()
            areas: List[Dict[str, Any]] = []
            index = w.crop_index() if kind == "crop" else w.forage_index()
            for m, items in index.items():
                if kind == "crop":
                    # 浇水/看作物时不能只给“成熟”格：Farm 新种作物未成熟，若被踢出
                    # crop_maps，WT 会去选 Forest 的野生大葱。优先 ready，其次活作物。
                    ready = [[c["x"], c["y"]] for c in items
                             if c.get("ready") and not c.get("dead")]
                    alive = [c for c in items if not c.get("dead")]
                    if ready:
                        tiles = ready
                        reason = f"{m} 真实成熟作物 {len(ready)} 处"
                    elif alive:
                        tiles = [[c["x"], c["y"]] for c in alive]
                        reason = f"{m} 生长中作物 {len(alive)} 处"
                    else:
                        tiles = []
                else:
                    tiles = [[c["x"], c["y"]] for c in items]
                    reason = f"{m} 真实地面采集物 {len(tiles)} 处"
                if tiles:
                    areas.append({
                        "map_name": m, "area_type": w.area_type(m), "target_tile": tiles[0],
                        "reason": reason,
                        "confidence": 0.8,
                    })
            areas.sort(key=lambda a: hops(str(a["map_name"])))
            add_candidates("crop_maps" if kind == "crop" else "forage_maps", areas, limit=4)
            if kind == "crop":
                plot_maps = [pm for pm in ("Farm", "IslandWest")
                             if w.has_map(pm) and (pm == current_map or w.hops(current_map, pm) <= 5)]
                plot_maps.sort(key=lambda pm: 0 if pm == current_map else w.hops(current_map, pm))
                plot_items = []
                for pm in plot_maps:
                    d = 0 if pm == current_map else w.hops(current_map, pm)
                    for p in w.farm_plots(pm)[:4]:
                        plot_items.append({
                            "map_name": pm, "area_type": "crop_area",
                            "target_tile": [int(p.get("x") or 0), int(p.get("y") or 0)],
                            "reason": f"{pm} 真实农田地块",
                            "confidence": 0.85 if pm == current_map else 0.75,
                            "hops": d,
                        })
                if plot_items:
                    brief["farm_plots"] = plot_items[:6]

        elif kind == "shipping_bin":
            w = self._w()
            bin_info = w.shipping_bin("Farm") if w.has_map("Farm") and ("Farm" in reach or current_map == "Farm") else None
            brief["shipping_bins"] = ([{
                "map_name": "Farm", "area_type": "shipping_bin",
                "target_tile": [int(bin_info["x"]), int(bin_info["y"])],
                "reason": "Farm 真实发货箱", "confidence": 0.95,
            }] if bin_info else [])

        elif kind == "chest":
            w = self._w()
            scan = [current_map] + [m for m in sorted(reach, key=reach.get) if m != current_map][:8]
            for extra_m in ("Farm", "FarmHouse"):
                if extra_m not in scan and w.has_map(extra_m) and w.hops(current_map, extra_m) <= 5:
                    scan.append(extra_m)
            chests = []
            for m in scan:
                tiles = self._map_objects(m)["chests"]
                if tiles:
                    chests.append({
                        "map_name": m, "area_type": "chest",
                        "target_tile": [tiles[0]["x"], tiles[0]["y"]],
                        "reason": f"{m} 真实箱子 {len(tiles)} 个",
                        "confidence": 0.9 if m == current_map else 0.78,
                        "hops": 0 if m == current_map else w.hops(current_map, m),
                    })
            brief["chests"] = chests[:4]

        elif kind in ("machine", "tv"):
            w = self._w()
            key = "machines" if kind == "machine" else "tvs"
            scan = [current_map] + [m for m in sorted(reach, key=reach.get) if m != current_map][:8]
            for extra_m in ("Farm", "FarmHouse", "Cellar"):
                if extra_m not in scan and w.has_map(extra_m) and w.hops(current_map, extra_m) <= 5:
                    scan.append(extra_m)
            items = []
            for m in scan:
                d = 0 if m == current_map else w.hops(current_map, m)
                for t in self._map_objects(m)[key][:3]:
                    items.append({
                        "map_name": m, "area_type": kind,
                        "target_tile": [t["x"], t["y"]],
                        "reason": f"{m} 真实{kind} {t.get('name') or ''}".strip(),
                        "confidence": 0.85 if m == current_map else 0.75,
                        "hops": d,
                    })
            brief["interactables"] = items[:6]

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
