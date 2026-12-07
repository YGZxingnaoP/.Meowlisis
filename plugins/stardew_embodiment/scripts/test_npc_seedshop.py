# -*- coding: utf-8 -*-
"""快进到 9:00 之后 → 进 SeedShop → 追 Pierre → 对话（受控单点验证）。

    python scripts/test_npc_seedshop.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.executor_v2 import ExecResult, StardewExecutorV2  # noqa: E402
from agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service  # noqa: E402
from agent.rest_client import StardewRestClient  # noqa: E402
from agent.world_data import WorldData  # noqa: E402


def clock(rest):
    return ((rest.state().get("meta") or {}).get("game") or {}).get("time") or 600


def main() -> int:
    rest = StardewRestClient()
    world = WorldData().load()
    ex = StardewExecutorV2(rest, world)
    md = MoveDecisionV3Service(world, str(PLUGIN / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"))
    ex.bind_move(MoveDecisionRunnerV3(rest, world, md))

    if clock(rest) < 900:
        ack = rest.command("wait", {"minutes": max(10, (900 - clock(rest)) // 10 * 10 + 10)}, timeout=300.0)
        print(f"[time] wait -> {ack.get('ok')} 现在 {clock(rest):04d}", flush=True)

    t0 = time.time()
    nav = ex.travel_md.travel("SeedShop")
    print(f"[travel] SeedShop ok={nav.get('ok')} {time.time() - t0:.0f}s {str(nav.get('reason'))[:80]}", flush=True)
    p = (rest.state().get("meta") or {}).get("player") or {}
    print(f"[travel] 现在 {p.get('location')}{(p.get('tile_x'), p.get('tile_y'))}", flush=True)

    res = ExecResult(mode="cross_map_then_track")
    ok = ex._track("npc", "Pierre", res, lambda s: print(f"  [track] {s}", flush=True))
    p2 = (rest.state().get("meta") or {}).get("player") or {}
    print(f"[track] ok={ok} {time.time() - t0:.0f}s 现在 {p2.get('location')}"
          f"{(p2.get('tile_x'), p2.get('tile_y'))}", flush=True)

    if ok:
        ack = rest.command("interact", {"npc": "Pierre"}, timeout=120.0)
        print(f"[talk] {ack.get('ok')} {str(ack.get('result'))[:150]}", flush=True)
        for _ in range(3):
            time.sleep(0.8)
            menu = (rest.state().get("meta") or {}).get("menu") or {}
            if menu.get("type"):
                print(f"[talk] 界面 {menu.get('type')}: {str(menu.get('text'))[:70]}", flush=True)
                ack2 = rest.command("dialogue", {}, timeout=60.0)
                print(f"[talk] 推进 {ack2.get('ok')} {str(ack2.get('result'))[:80]}", flush=True)
                if not (menu.get("options")):
                    break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
