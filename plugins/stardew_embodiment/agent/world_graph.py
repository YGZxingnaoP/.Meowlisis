# -*- coding: utf-8 -*-
"""WorldGraph：从真实导出的 GameLocation.warps 构建跨图拓扑。

绝不使用手写坐标。数据来源：
    datasets/real_world/maps/<location>.json -> location.warps
每个 warp 的 (x,y) 是出发图上的真实传送格，target_x/target_y 是目标图落点。
"""
from __future__ import annotations

import heapq
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class WarpEdge:
    from_map: str
    to_map: str
    warp_tile: Tuple[int, int]
    entry_tile: Tuple[int, int]
    travel_cost: float = 10.0
    label: str = ""


@dataclass
class MultiMapTravelPlan:
    destination: str
    legs: List[WarpEdge]
    current_leg_index: int = 0
    reason: str = ""
    final_focus_goal: str = ""

    def is_arrived(self, current_map: str) -> bool:
        return current_map == self.destination or self.current_leg_index >= len(self.legs)

    def current_leg(self) -> Optional[WarpEdge]:
        if 0 <= self.current_leg_index < len(self.legs):
            return self.legs[self.current_leg_index]
        return None

    def advance_on_map_changed(self, new_map: str) -> Tuple[bool, Optional[WarpEdge]]:
        if new_map == self.destination:
            self.current_leg_index = len(self.legs)
            return True, None
        for idx in range(self.current_leg_index, len(self.legs)):
            if self.legs[idx].from_map == new_map:
                self.current_leg_index = idx
                return False, self.legs[idx]
        if self.current_leg_index < len(self.legs) and self.legs[self.current_leg_index].to_map == new_map:
            self.current_leg_index += 1
            if self.current_leg_index >= len(self.legs):
                return True, None
            return False, self.legs[self.current_leg_index]
        return False, None


def _parse_warp_property(value: str, touch: bool) -> Optional[Tuple[str, int, int]]:
    parts = [p.strip('"') for p in str(value or "").replace("\t", " ").split(" ") if p.strip()]
    if not parts:
        return None
    head = parts[0]
    if head == "WarpCommunityCenter":
        return "CommunityCenter", 0, 0
    if head in ("Warp", "MagicWarp"):
        if len(parts) < 4:
            return None
        if touch and not parts[1].lstrip("-").isdigit():
            return parts[1], _int(parts[2]), _int(parts[3])
        return parts[3], _int(parts[1]), _int(parts[2])
    if head in ("LockedDoorWarp", "WarpMensLocker", "WarpWomensLocker"):
        if len(parts) < 4:
            return None
        return parts[3], _int(parts[1]), _int(parts[2])
    return None


def _int(value: str) -> int:
    try:
        return int(value)
    except Exception:  # noqa: BLE001
        return 0


class WorldGraph:
    def __init__(self, edges: Optional[List[WarpEdge]] = None, data_dir: Optional[str | Path] = None) -> None:
        self._adj: Dict[str, List[WarpEdge]] = {}
        self.locations: Dict[str, Dict[str, str]] = {}
        if data_dir:
            self.load_real_data(Path(data_dir))
        for edge in edges or []:
            self.add_edge(edge)

    def load_real_data(self, data_dir: Path) -> None:
        maps_dir = Path(data_dir) / "maps"
        if not maps_dir.is_dir():
            return
        for path in sorted(maps_dir.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                loc = payload.get("location") or {}
            except Exception:  # noqa: BLE001
                continue
            name = str(loc.get("name") or "")
            if not name:
                continue
            self.locations[name] = {
                "display": str(loc.get("display") or ""),
                "width": str(loc.get("width") or ""),
                "height": str(loc.get("height") or ""),
            }
            for warp in list(loc.get("warps") or []):
                target = str(warp.get("target") or "")
                if not target:
                    continue
                self.add_edge(
                    WarpEdge(
                        from_map=name,
                        to_map=target,
                        warp_tile=(int(warp.get("x") or 0), int(warp.get("y") or 0)),
                        entry_tile=(int(warp.get("target_x") or 0), int(warp.get("target_y") or 0)),
                        label=f"{name}->{target}",
                    )
                )

            # 门的 Action / 踩上去的 TouchAction 也是真实出口；warps 列表并不包含它们。
            for tp in list(loc.get("tile_properties") or []):
                x, y = int(tp.get("x") or 0), int(tp.get("y") or 0)
                props = tp.get("props") or {}
                for key in ("Action", "TouchAction"):
                    parsed = _parse_warp_property(str(props.get(key) or ""), key == "TouchAction")
                    if not parsed:
                        continue
                    target, tx, ty = parsed
                    self.add_edge(
                        WarpEdge(
                            from_map=name,
                            to_map=target,
                            warp_tile=(x, y),
                            entry_tile=(tx, ty),
                            label=f"{name}->{target}@{x},{y}",
                        )
                    )
            for b in list(loc.get("buildings") or []):
                target = str(b.get("indoors") or "")
                if not target:
                    continue
                self.add_edge(
                    WarpEdge(
                        from_map=name,
                        to_map=target,
                        warp_tile=(
                            int(b.get("x") or 0) + int(b.get("door_x") or 0),
                            int(b.get("y") or 0) + int(b.get("door_y") or 0),
                        ),
                        entry_tile=(0, 0),
                        label=f"{name}->{target} building",
                    )
                )

    def add_edge(self, edge: WarpEdge) -> None:
        self._adj.setdefault(edge.from_map, []).append(edge)

    def normalize_location(self, raw_name: str) -> str:
        return str(raw_name or "").strip()

    def find_route(self, start_map: str, goal_map: str) -> Optional[List[WarpEdge]]:
        s = self.normalize_location(start_map)
        g = self.normalize_location(goal_map)
        if s == g:
            return []
        pq: List[Tuple[float, str]] = [(0.0, s)]
        dist: Dict[str, float] = {s: 0.0}
        prev_edge: Dict[str, WarpEdge] = {}
        visited = set()
        while pq:
            cost, cur = heapq.heappop(pq)
            if cur in visited:
                continue
            visited.add(cur)
            if cur == g:
                legs: List[WarpEdge] = []
                node = g
                while node in prev_edge:
                    edge = prev_edge[node]
                    legs.append(edge)
                    node = edge.from_map
                legs.reverse()
                return legs
            for edge in self._adj.get(cur, []):
                nc = cost + edge.travel_cost
                if nc < dist.get(edge.to_map, float("inf")):
                    dist[edge.to_map] = nc
                    prev_edge[edge.to_map] = edge
                    heapq.heappush(pq, (nc, edge.to_map))
        return None

    def build_travel_plan(
        self,
        start_map: str,
        goal_map: str,
        reason: str = "",
        final_focus_goal: str = "",
    ) -> Optional[MultiMapTravelPlan]:
        dest = self.normalize_location(goal_map)
        legs = self.find_route(start_map, dest)
        if legs is None:
            return None
        return MultiMapTravelPlan(
            destination=dest,
            legs=legs,
            reason=reason,
            final_focus_goal=final_focus_goal or f"arrived_{dest.lower()}",
        )


if __name__ == "__main__":
    import sys

    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("datasets/real_world")
    wg = WorldGraph(data_dir=root)
    print(f"locations={len(wg.locations)} edges={sum(len(v) for v in wg._adj.values())}")
    for src, dst in (("Farm", "Mine"), ("Beach", "Mine"), ("Forest", "SeedShop")):
        plan = wg.build_travel_plan(src, dst, reason="自检")
        print(src, "->", dst, ":", plan and " -> ".join([src] + [e.to_map for e in plan.legs]))
