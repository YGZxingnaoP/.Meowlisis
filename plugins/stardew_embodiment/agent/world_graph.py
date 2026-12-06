# -*- coding: utf-8 -*-
"""
WorldGraph: 星露谷确定性跨图拓扑路由器（纯算法 Dijkstra，绝不消耗 LLM Token）
职责：
- 主 LLM 只需说出高层目的地 travel_to("Mine") / travel_to("SeedShop") / travel_to("FarmHouse")；
- WorldGraph 瞬间算出完整跨图序列与每跳的 Warp Tile（传送门坐标）；
- 插件自动将每一跳交给 MoveDecision 执行单图移动，收到 SMAPI MapChanged 后无缝接力下一跳，
  直到真正抵达最终目的地才唤醒主 LLM。
"""
from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class WarpEdge:
    from_map: str
    to_map: str
    warp_tile: Tuple[int, int]   # 当前地图上触发传送的出口坐标
    entry_tile: Tuple[int, int]  # 进入目标地图后的落点坐标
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
        """
        当 SMAPI 推送 MapChanged 时调用：
        返回 (arrived_final_destination, next_leg_to_walk)。
        """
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


# 星露谷核心室外 + 室内传送拓扑（可在真机启动时用 SMAPI Game1.locations 动态刷新校准坐标）
STARDEW_DEFAULT_WARPS: List[WarpEdge] = [
    # Farm 双向连通
    WarpEdge("Farm", "FarmHouse", (64, 14), (3, 11), 4.0, "农舍大门"),
    WarpEdge("FarmHouse", "Farm", (3, 12), (64, 15), 4.0, "出农舍"),
    WarpEdge("Farm", "Greenhouse", (28, 16), (10, 23), 6.0, "温室入口"),
    WarpEdge("Greenhouse", "Farm", (10, 24), (28, 17), 6.0, "出温室"),
    WarpEdge("Farm", "Backwoods", (40, 0), (14, 39), 12.0, "农场北出口→后山"),
    WarpEdge("Backwoods", "Farm", (14, 40), (40, 1), 12.0, "后山南下→农场"),
    WarpEdge("Farm", "BusStop", (79, 16), (0, 23), 10.0, "农场东出口→巴士站"),
    WarpEdge("BusStop", "Farm", (0, 23), (78, 16), 10.0, "巴士站西归→农场"),
    WarpEdge("Farm", "Forest", (40, 64), (66, 0), 14.0, "农场南出口→煤矿森林"),
    WarpEdge("Forest", "Farm", (66, 0), (40, 63), 14.0, "煤矿森林北上→农场"),

    # Backwoods <-> Mountain <-> Mine / ScienceHouse
    WarpEdge("Backwoods", "Mountain", (49, 14), (0, 13), 12.0, "后山东行→山区"),
    WarpEdge("Mountain", "Backwoods", (0, 13), (48, 14), 12.0, "山区西行→后山"),
    WarpEdge("Mountain", "Mine", (54, 5), (18, 13), 10.0, "山区矿洞入口"),
    WarpEdge("Mine", "Mountain", (18, 14), (54, 6), 10.0, "出矿洞→山区"),
    WarpEdge("Mountain", "ScienceHouse", (12, 25), (6, 24), 6.0, "罗宾木匠店入口"),
    WarpEdge("ScienceHouse", "Mountain", (6, 25), (12, 26), 6.0, "出木匠店"),
    WarpEdge("Mountain", "Town", (15, 40), (80, 0), 14.0, "山区南下→鹈鹕镇"),
    WarpEdge("Town", "Mountain", (80, 0), (15, 39), 14.0, "鹈鹕镇北上→山区"),

    # BusStop <-> Town <-> Indoor Shops / Beach / Forest
    WarpEdge("BusStop", "Town", (44, 23), (0, 54), 10.0, "巴士站东行→鹈鹕镇"),
    WarpEdge("Town", "BusStop", (0, 54), (43, 23), 10.0, "鹈鹕镇西行→巴士站"),
    WarpEdge("Town", "SeedShop", (43, 56), (6, 29), 5.0, "皮埃尔杂货店大门"),
    WarpEdge("SeedShop", "Town", (6, 30), (43, 57), 5.0, "出杂货店"),
    WarpEdge("Town", "Saloon", (45, 70), (14, 24), 5.0, "星之果实餐吧"),
    WarpEdge("Saloon", "Town", (14, 25), (45, 71), 5.0, "出餐吧"),
    WarpEdge("Town", "Blacksmith", (94, 81), (5, 19), 6.0, "克林特铁匠铺"),
    WarpEdge("Blacksmith", "Town", (5, 20), (94, 82), 6.0, "出铁匠铺"),
    WarpEdge("Town", "Museum", (101, 89), (3, 14), 6.0, "博物馆大门"),
    WarpEdge("Museum", "Town", (3, 15), (101, 90), 6.0, "出博物馆"),
    WarpEdge("Town", "Beach", (54, 109), (38, 0), 12.0, "鹈鹕镇南桥→海滩"),
    WarpEdge("Beach", "Town", (38, 0), (54, 108), 12.0, "海滩北上→鹈鹕镇"),
    WarpEdge("Town", "Forest", (0, 90), (119, 25), 14.0, "鹈鹕镇西南→煤矿森林"),
    WarpEdge("Forest", "Town", (119, 25), (1, 90), 14.0, "煤矿森林东行→鹈鹕镇"),

    # Beach <-> FishShop & Forest <-> AnimalShop / WizardHouse
    WarpEdge("Beach", "FishShop", (30, 33), (5, 9), 5.0, "威利鱼店入口"),
    WarpEdge("FishShop", "Beach", (5, 10), (30, 34), 5.0, "出鱼店"),
    WarpEdge("Forest", "AnimalShop", (90, 15), (13, 19), 6.0, "玛妮牧场入口"),
    WarpEdge("AnimalShop", "Forest", (13, 20), (90, 16), 6.0, "出玛妮牧场"),
    WarpEdge("Forest", "WizardHouse", (5, 26), (8, 24), 8.0, "法师塔大门"),
    WarpEdge("WizardHouse", "Forest", (8, 25), (5, 27), 8.0, "出法师塔"),
]


# 地图名常见别名归一（防止主 LLM 输出小写或中文别名找不到图）
LOCATION_ALIASES: Dict[str, str] = {
    "farm": "Farm", "农场": "Farm",
    "farmhouse": "FarmHouse", "家": "FarmHouse", "农舍": "FarmHouse",
    "mine": "Mine", "mine_floor_5": "Mine", "矿洞": "Mine",
    "town": "Town", "pelican_town": "Town", "小镇": "Town", "鹈鹕镇": "Town",
    "forest": "Forest", "煤矿森林": "Forest", "森林": "Forest",
    "mountain": "Mountain", "山区": "Mountain",
    "beach": "Beach", "海滩": "Beach",
    "seedshop": "SeedShop", "皮埃尔杂货店": "SeedShop", "杂货店": "SeedShop",
    "sciencehouse": "ScienceHouse", "木匠店": "ScienceHouse",
    "fishshop": "FishShop", "鱼店": "FishShop",
    "animalshop": "AnimalShop", "玛妮牧场": "AnimalShop",
    "saloon": "Saloon", "餐吧": "Saloon",
    "museum": "Museum", "博物馆": "Museum",
    "busstop": "BusStop", "巴士站": "BusStop",
    "greenhouse": "Greenhouse", "温室": "Greenhouse",
}


class WorldGraph:
    def __init__(self, edges: Optional[List[WarpEdge]] = None) -> None:
        self._adj: Dict[str, List[WarpEdge]] = {}
        for edge in (edges if edges is not None else STARDEW_DEFAULT_WARPS):
            self.add_edge(edge)

    def add_edge(self, edge: WarpEdge) -> None:
        self._adj.setdefault(edge.from_map, []).append(edge)

    def normalize_location(self, raw_name: str) -> str:
        key = (raw_name or "").strip()
        if key in self._adj:
            return key
        return LOCATION_ALIASES.get(key.lower(), key)

    def find_route(self, start_map: str, goal_map: str) -> Optional[List[WarpEdge]]:
        """Dijkstra 跨图最短路径：返回依次要经过的 WarpEdge 列表；已在目的地返回空列表 []；不可达返回 None。"""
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
                    e = prev_edge[node]
                    legs.append(e)
                    node = e.from_map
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
    wg = WorldGraph()
    for src, dst in (("Farm", "Mine"), ("Beach", "Mine"), ("Forest", "SeedShop"), ("Mine", "FarmHouse")):
        plan = wg.build_travel_plan(src, dst, reason="自检测试")
        assert plan is not None
        hops = " -> ".join([src] + [leg.to_map for leg in plan.legs])
        print(f"[PASS] {src:10s} => {dst:10s} ({len(plan.legs)} 跳, 中途 0 LLM Token): {hops}")
