# -*- coding: utf-8 -*-
"""性能契约：状态 brief 不允许读 /world/location；地图缓存只请求一次。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.agent_controller import StardewAgentController  # noqa: E402
from agent.rest_client import StardewRestClient  # noqa: E402
from agent.world_data import WorldData  # noqa: E402


class NoLocationRest:
    """任何 /world/location 调用都视为失败。"""

    def state(self):
        return {"meta": {
            "game": {"time": 900, "season": "spring", "day": 3, "year": 1},
            "player": {"location": "SeedShop", "tile_x": 4, "tile_y": 19,
                       "energy": 200, "max_energy": 270, "health": 100, "max_health": 100,
                       "money": 2500, "inventory_slots": 12, "used_slots": 9},
            "inventory": [{"name": "木材", "count": 450, "category": -15}],
            "farm": {"crops": 30, "ready": 0, "thirsty": 30, "empty_dirt": 0, "debris": 0},
            "npcs": [], "pets": [], "menu": {},
        }}

    def location(self, *a, **k):
        raise AssertionError("brief 不应调用 /world/location")


class CountingRest(StardewRestClient):
    def __init__(self):
        super().__init__()
        self.calls = 0

    def location(self, name, passability=True):
        self.calls += 1
        return {"name": name, "objects": [], "tile_properties": []}


def main() -> int:
    world = WorldData().load()
    ctl = StardewAgentController(rest=NoLocationRest(), world=world, wt_service=None,
                                 executor=None, memory=None, llm_chat_fn=None)
    brief = ctl._state_brief()
    assert brief["location"] == "SeedShop"
    assert any("BuyBackpack" in (a.get("action") or "") for a in brief["action_tiles"]), brief["action_tiles"]
    print("brief_without_location PASS", len(brief["action_tiles"]))

    r = CountingRest()
    r.location_cached("Town", 5.0)
    r.location_cached("Town", 5.0)
    assert r.calls == 1, r.calls
    print("location_cache PASS calls", r.calls)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
