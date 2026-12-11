"""真实世界索引：作物/可开垦田/采集物（WorldData mixin）。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

class WorldFarmMixin:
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

    def _game_table(self, filename: str) -> Dict[str, Any]:
        with self._lock:
            if filename in self._game_data:
                return self._game_data[filename]
            path = Path(self.data_dir) / "game_data" / filename
            if not path.is_file():
                self._game_data[filename] = {}
                return {}
            try:
                data = json.loads(path.read_text(encoding="utf-8")).get("data") or {}
            except Exception:
                data = {}
            self._game_data[filename] = data if isinstance(data, dict) else {}
            return self._game_data[filename]

    def crop_catalog(self) -> Dict[str, Dict[str, Any]]:
        """种子 id -> 季节/成熟天数/再生/价格；来自游戏自己的 Data__Crops/Objects。"""
        crops = self._game_table("Data__Crops.json")
        objects = self._game_table("Data__Objects.json")
        season_names = ("spring", "summer", "fall", "winter")
        out: Dict[str, Dict[str, Any]] = {}
        for seed_id, row in crops.items():
            if not isinstance(row, dict):
                continue
            try:
                seasons = [season_names[int(s)] for s in (row.get("Seasons") or []) if 0 <= int(s) < 4]
            except (TypeError, ValueError):
                seasons = []
            try:
                days = sum(int(x) for x in (row.get("DaysInPhase") or []))
            except (TypeError, ValueError):
                days = 0
            harvest_id = str(row.get("HarvestItemId") or "")
            seed_obj = objects.get(str(seed_id)) or {}
            harvest_obj = objects.get(harvest_id) or {}
            out[str(seed_id)] = {
                "seed_id": str(seed_id),
                "seed_name": str(seed_obj.get("Name") or ""),
                "harvest_id": harvest_id,
                "harvest_name": str(harvest_obj.get("Name") or ""),
                "seasons": seasons,
                "days": days,
                "regrow": int(row.get("RegrowDays") or -1),
                "seed_price": int(seed_obj.get("Price") or 0),
                "sell_price": int(harvest_obj.get("Price") or 0),
                "needs_watering": bool(row.get("NeedsWatering", True)),
            }
        return out

    def farm_plots(self, name: str = "Farm", max_plots: int = 8) -> List[Dict[str, Any]]:
        """真实可开垦的候选矩形：全部 Diggable + 可站，按面积/离农舍距离排序。"""
        with self._lock:
            cache_key = f"{name}:{int(max_plots)}"
            if cache_key in self._farm_plots_cache:
                return [dict(p) for p in self._farm_plots_cache[cache_key]]
            loc = self.map_payload(name) or {}
            width = int(loc.get("width") or 0)
            height = int(loc.get("height") or 0)
            if not (width and height):
                return []
            passability = loc.get("passability") or []
            diggable = set()
            for tp in loc.get("tile_properties") or []:
                props = tp.get("props") or {}
                if "Diggable" in props:
                    diggable.add((int(tp.get("x") or 0), int(tp.get("y") or 0)))
            if not diggable:
                return []
            objects = {(int(o.get("x") or 0), int(o.get("y") or 0)) for o in (loc.get("objects") or [])}
            clearable_objs = set()
            for o in loc.get("objects") or []:
                nm = str(o.get("name") or "")
                if nm in ("Stone", "Weeds", "Twig") or bool(o.get("is_spawned_object")):
                    clearable_objs.add((int(o.get("x") or 0), int(o.get("y") or 0)))
            features = set()
            clearable_feats = set()
            for t in loc.get("terrain_features") or []:
                pos = (int(t.get("x") or 0), int(t.get("y") or 0))
                typ = str(t.get("type") or "")
                features.add(pos)
                if typ in ("Grass", "HoeDirt"):
                    clearable_feats.add(pos)
                elif typ == "Tree" and int(t.get("growth") or 0) <= 3:
                    clearable_feats.add(pos)
            permanent = set()
            for c in loc.get("resource_clumps") or []:
                bx, by = int(c.get("x") or 0), int(c.get("y") or 0)
                bw, bh = int(c.get("width") or 2), int(c.get("height") or 2)
                for yy in range(by, by + max(1, bh)):
                    for xx in range(bx, bx + max(1, bw)):
                        permanent.add((xx, yy))
            for b in loc.get("buildings") or []:
                bx, by = int(b.get("x") or 0), int(b.get("y") or 0)
                bw, bh = int(b.get("width") or 1), int(b.get("height") or 1)
                for yy in range(by, by + max(1, bh)):
                    for xx in range(bx, bx + max(1, bw)):
                        permanent.add((xx, yy))
            clearable = clearable_objs | clearable_feats
            obstacles = objects | features

            def usable(x: int, y: int) -> bool:
                if not (0 <= x < width and 0 <= y < height):
                    return False
                if (x, y) not in diggable or (x, y) in permanent:
                    return False
                if passability:
                    try:
                        cell = passability[y][x]
                    except (IndexError, TypeError):
                        return False
                    if isinstance(cell, dict):
                        if bool(cell.get("touch_warp")):
                            return False
                        if bool(cell.get("passable")):
                            return True
                        return (x, y) in clearable
                    return bool(cell) or (x, y) in clearable
                return True

            pref = [[0] * (width + 1) for _ in range(height + 1)]
            for y in range(height):
                row_sum = 0
                for x in range(width):
                    row_sum += 1 if usable(x, y) else 0
                    pref[y + 1][x + 1] = pref[y][x + 1] + row_sum

            def rect_valid(x: int, y: int, w: int, h: int) -> bool:
                if x < 0 or y < 0 or x + w > width or y + h > height:
                    return False
                total = pref[y + h][x + w] - pref[y][x + w] - pref[y + h][x] + pref[y][x]
                return total >= w * h

            farmhouse = None
            for b in loc.get("buildings") or []:
                if "farmhouse" in str(b.get("type") or b.get("name") or "").lower():
                    farmhouse = (int(b.get("x") or 0), int(b.get("y") or 0))
                    break
            if farmhouse is None:
                farmhouse = (64, 15)

            sizes = ((10, 10), (8, 8), (6, 6), (5, 6), (4, 5), (3, 4), (3, 3))
            cands: List[Dict[str, Any]] = []
            for (w, h) in sizes:
                step = 2
                for y in range(0, max(0, height - h + 1), step):
                    for x in range(0, max(0, width - w + 1), step):
                        if not rect_valid(x, y, w, h):
                            continue
                        obs = sum(1 for yy in range(y, y + h) for xx in range(x, x + w)
                                  if (xx, yy) in obstacles)
                        if obs > w * h * 0.45:
                            continue
                        dist = abs(x + w // 2 - farmhouse[0]) + abs(y + h // 2 - farmhouse[1])
                        cands.append({"x": x, "y": y, "width": w, "height": h,
                                      "area": w * h, "obstacles": obs, "distance": dist})
            cands.sort(key=lambda c: (-c["area"], c["obstacles"], c["distance"]))
            picked: List[Dict[str, Any]] = []
            for c in cands:
                overlap = False
                for p in picked:
                    ix = max(0, min(c["x"] + c["width"], p["x"] + p["width"]) - max(c["x"], p["x"]))
                    iy = max(0, min(c["y"] + c["height"], p["y"] + p["height"]) - max(c["y"], p["y"]))
                    if ix * iy > 0.5 * c["area"]:
                        overlap = True
                        break
                if overlap:
                    continue
                picked.append(c)
                if len(picked) >= max_plots:
                    break
            for i, p in enumerate(picked, 1):
                p["plot_id"] = f"P{i}"
            self._farm_plots_cache[cache_key] = picked
            return [dict(p) for p in picked]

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

    def crop_index(self) -> Dict[str, List[Dict[str, Any]]]:
        with self._lock:
            if self._crop_index is not None:
                return self._crop_index
            idx: Dict[str, List[Dict[str, Any]]] = {}
            # 只扫真正的种植地图；Forest 的春季大葱是野外 HoeDirt，不是农田作物，
            # 不能进 crop_index，否则第二天会污染 WT 的 crop_maps。
            for m in ("Farm", "Greenhouse", "IslandWest", "IslandNorth"):
                if not self.has_map(m):
                    continue
                try:
                    crops = self.crops(m)
                except Exception:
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
                except Exception:
                    continue
                if items:
                    idx[m] = items
            self._forage_index = idx
            return idx
