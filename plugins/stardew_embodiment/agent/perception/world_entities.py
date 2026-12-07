# -*- coding: utf-8 -*-
"""真实世界索引：NPC / 宠物 / 日程 / 多时段观测 / 实时快照（WorldData mixin）。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from .world_index import AREA_BY_MAP, _resolve_clock


class WorldEntitiesMixin:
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
