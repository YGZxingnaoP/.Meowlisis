# -*- coding: utf-8 -*-
"""观察玩家当前位置附近：哪些格 /step 真的走不了（游戏实时碰撞 vs 导出快照）。"""
from __future__ import annotations

import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
ROOT = PLUGIN.parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.rest_client import StardewRestClient  # noqa: E402
from agent.world_data import WorldData  # noqa: E402

DIRS = {0: (0, -1), 1: (1, 0), 2: (0, 1), 3: (-1, 0)}
NAMES = {0: "up", 1: "right", 2: "down", 3: "left"}


def main() -> int:
    rest = StardewRestClient()
    world = WorldData().load()
    meta = (rest.state().get("meta") or {})
    pl = meta.get("player") or {}
    loc = str(pl.get("location") or "")
    x, y = int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0)
    print(f"[pos] {loc} ({x},{y})")
    loc_data = world.map_payload(loc) or {}
    passability = loc_data.get("passability") or []
    print("[snapshot 4-neighbors] " + ", ".join(
        f"{NAMES[d]}({x+dx},{y+dy})={'P' if (0 <= y+dy < len(passability) and 0 <= x+dx < len(passability[y+dy]) and passability[y+dy][x+dx].get('passable')) else 'X'}"
        for d, (dx, dy) in DIRS.items()))

    # 逐方向真实 /step 试探（每步后走回原位）
    for d, (dx, dy) in DIRS.items():
        before = (rest.state().get("meta") or {}).get("player") or {}
        bpos = (int(before.get("tile_x") or 0), int(before.get("tile_y") or 0))
        try:
            ack = rest.step(d)
            msg = str(ack.get("result") or "")[:60]
        except Exception as exc:  # noqa: BLE001
            msg = f"EXC {exc}"
        time.sleep(0.35)
        after = (rest.state().get("meta") or {}).get("player") or {}
        apos = (int(after.get("tile_x") or 0), int(after.get("tile_y") or 0))
        moved = apos != bpos
        print(f"  step {NAMES[d]:5s} -> moved={moved} from{bpos} to{apos} msg={msg}")
        if moved:
            back = {0: 2, 2: 0, 1: 3, 3: 1}[d]
            rest.step(back)
            time.sleep(0.35)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
