# -*- coding: utf-8 -*-
"""验证床上/家具旁的站位：直接对 FarmHouse 的床格调用 _adjacent_stand，
确认它不会返回被家具占住的格子。"""
import sys

sys.path.insert(0, r"D:\.Meowlisis\plugins\stardew_embodiment")

from agent.executor_v2 import StardewExecutorV2
from agent.rest_client import StardewRestClient
from agent.world_data import WorldData

r = StardewRestClient()
w = WorldData().load()
ex = StardewExecutorV2(r, w)

payload = r.location("FarmHouse") or {}
width, height = int(payload.get("width") or 0), int(payload.get("height") or 0)
grid = payload.get("passability")
print(f"FarmHouse {width}x{height}")
for tile in [(9, 9), (10, 9), (9, 8), (10, 10)]:
    stand = ex._adjacent_stand("FarmHouse", tile)
    ok = bool(stand) and bool(grid[stand[1]][stand[0]]) if (stand and grid) else None
    print(f"  目标 {tile} -> 站位 {stand} 该格可站={ok}")
