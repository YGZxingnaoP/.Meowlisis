# -*- coding: utf-8 -*-
"""真机连接点专项：①精准踩入目标 Warp（应切图）②路过非目标 Warp 不得误踩。

每步都重新读取真实位置/地图，任何 travel 失败就重试，绝不使用过期坐标。
"""
from __future__ import annotations

import random
import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
ROOT = PLUGIN.parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service  # noqa: E402
from agent.rest_client import StardewRestClient, StardewRestError  # noqa: E402
from agent.world_data import WorldData  # noqa: E402


def where(rest):
    pl = (rest.state().get("meta") or {}).get("player") or {}
    return str(pl.get("location") or ""), (int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0))


def goto_map(rest, name: str, tries: int = 3):
    for _ in range(tries):
        loc, pos = where(rest)
        if loc == name:
            return True, pos
        try:
            rest.command("travel_to", {"location": name, "detour": True}, timeout=300.0)
        except StardewRestError:
            pass
        time.sleep(1.2)
    loc, pos = where(rest)
    return loc == name, pos


def main() -> int:
    rest = StardewRestClient()
    world = WorldData().load()
    svc = MoveDecisionV3Service(world, str(ROOT / "plugins/stardew_embodiment/checkpoints/movedecision_v3/movedecision_2d.onnx"))
    runner = MoveDecisionRunnerV3(rest, world, svc)

    for name in ("BusStop", "FarmHouse", "SeedShop", "Town"):
        ok_map, pos = goto_map(rest, name)
        if not ok_map:
            print(f"[{name}] travel 失败，跳过")
            continue
        live = rest.location(name)
        m = svc.load_map(live, name)
        if m is None or not m.portals:
            print(f"[{name}] 无连接点（{0 if m is None else len(m.portals)}），跳过")
            continue
        loc, pos = where(rest)
        print(f"\n[{name}] at {pos} portals={len(m.portals)}")

        # ① approach & enter
        target = next((p for p in sorted(m.portals) if svc.plan_astar(m, pos, p)), None)
        if target:
            print(f"[approach] {pos} -> {target}（intended）")
            res = runner.walk(m, target, goal=target, hazard=[q for q in m.portals if q != target])
            time.sleep(1.3)
            loc2, pos2 = where(rest)
            print(f"[approach] ok={res.get('ok')} fallback={res.get('fallback')} steps={res.get('steps')} "
                  f"model_steps={res.get('model_steps')} -> {loc2} {pos2} "
                  f"{'切图 ✓' if loc2 != name else '未切图'}")
        # 回到该图再测 avoid
        ok_map, pos = goto_map(rest, name)
        if not ok_map:
            continue
        live = rest.location(name)
        m = svc.load_map(live, name)
        portals = sorted(m.portals)
        rng = random.Random(21)
        cells = [(x, y) for y in range(m.height) for x in range(m.width) if m.passable[y, x]]
        rng.shuffle(cells)
        goal = None
        for t in cells:
            if t in set(portals):
                continue
            p = svc.plan_astar(m, pos, t, forbid=set(portals))
            if p and 5 <= len(p) - 1 <= 14:
                goal = t
                break
        if goal:
            print(f"[avoid] {pos} -> {goal}（hazard=全部连接点）")
            res = runner.walk(m, goal, goal=goal, hazard=portals)
            time.sleep(0.8)
            loc3, pos3 = where(rest)
            print(f"[avoid] ok={res.get('ok')} steps={res.get('steps')} -> {loc3} {pos3} "
                  f"{'误踩切图 ✗' if loc3 != name else '未误踩 ✓'} 到达={pos3 == goal}")
        return 0
    print("没找到可测的连接点地图")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
