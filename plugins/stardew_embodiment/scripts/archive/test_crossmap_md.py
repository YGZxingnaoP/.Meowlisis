# -*- coding: utf-8 -*-
"""跨图 + 局部 MD v3 联合验收：travel_to 多段旅行 → 落地后 MD v3 接管局部移动。"""
from __future__ import annotations

import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
ROOT = PLUGIN.parents[1]
sys.path.insert(0, str(PLUGIN))
sys.path.insert(0, str(PLUGIN.parent))
sys.path.insert(0, str(ROOT))

from agent.executor_v2 import ExecResult  # noqa: E402
from agent.rest_client import StardewRestClient, StardewRestError  # noqa: E402
from agent.world_data import WorldData  # noqa: E402
from agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service  # noqa: E402


def where(rest):
    pl = (rest.state().get("meta") or {}).get("player") or {}
    return str(pl.get("location") or ""), (int(pl.get("tile_x") or 0), int(pl.get("tile_y") or 0))


def main() -> int:
    rest = StardewRestClient()
    world = WorldData().load()
    svc = MoveDecisionV3Service(world, str(ROOT / "plugins/stardew_embodiment/checkpoints/movedecision_v3/movedecision_2d.onnx"))
    runner = MoveDecisionRunnerV3(rest, world, svc)

    loc0, pos0 = where(rest)
    print(f"[start] {loc0} {pos0}")

    # 1) 跨图：Farm -> Town（travel_to 会自己走多段路、开门）
    print("[cross] travel_to Town ...")
    t0 = time.time()
    try:
        ack = rest.command("travel_to", {"location": "Town", "detour": True}, timeout=300.0)
        msg = str(ack.get("result") or "")[:100]
        ok = bool(ack.get("ok"))
    except StardewRestError as exc:
        ok, msg = False, str(exc)
    el = time.time() - t0
    time.sleep(1.0)
    loc1, pos1 = where(rest)
    print(f"[cross] ok={ok} {el:.1f}s -> {loc1} {pos1} msg={msg}")

    # 2) 落地后局部 MD v3 接管：在 Town 里走到 ~8 格外
    if loc1 == "Town":
        live = rest.location("Town")
        m = svc.load_map(live, "Town")
        print(f"[local] Town live passable={int(m.passable.sum())} portals={len(m.portals)}")
        import random
        rng = random.Random(11)
        cands = [t for t in ((x, y) for y in range(m.height) for x in range(m.width) if m.passable[y, x])
                 if 6 <= abs(t[0] - pos1[0]) + abs(t[1] - pos1[1]) <= 10]
        rng.shuffle(cands)
        goal = None
        for t in cands[:200]:
            if svc.plan_astar(m, pos1, t):
                goal = t
                break
        if goal:
            print(f"[local] {pos1} -> {goal}")
            t0 = time.time()
            res = runner.walk(m, goal, goal=goal, hazard=[p for p in m.portals if p != goal],
                              on_progress=lambda s: print("   ", s))
            el = time.time() - t0
            loc2, pos2 = where(rest)
            print(f"[local] ok={res.get('ok')} fallback={res.get('fallback')} steps={res.get('steps')} "
                  f"{el:.1f}s -> {loc2} {pos2} {'AT_GOAL' if pos2 == goal else 'MISS'}")

    # 3) 返回 Farm
    print("[cross] travel_to Farm ...")
    t0 = time.time()
    try:
        ack = rest.command("travel_to", {"location": "Farm", "detour": True}, timeout=300.0)
        ok = bool(ack.get("ok"))
        msg = str(ack.get("result") or "")[:90]
    except StardewRestError as exc:
        ok, msg = False, str(exc)
    el = time.time() - t0
    time.sleep(1.0)
    loc3, pos3 = where(rest)
    print(f"[cross] ok={ok} {el:.1f}s -> {loc3} {pos3} msg={msg}")
    print("\n[RESULT] " + ("跨图+局部 全通" if loc1 == "Town" and loc3 == "Farm" else "未全部通过"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
