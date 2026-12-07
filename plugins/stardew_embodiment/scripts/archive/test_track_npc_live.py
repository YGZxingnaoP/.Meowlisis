# -*- coding: utf-8 -*-
"""受控测试：NPC 追踪（跨图 → 追到人旁边 → 对话），全程 LLM 无关，只看 WT/MD 层。

    python scripts/test_track_npc_live.py --name Pierre
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.executor_v2 import ExecResult, StardewExecutorV2  # noqa: E402
from agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service  # noqa: E402
from agent.rest_client import StardewRestClient  # noqa: E402
from agent.world_data import WorldData  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="Pierre")
    args = ap.parse_args()

    rest = StardewRestClient()
    world = WorldData().load()
    ex = StardewExecutorV2(rest, world)
    md = MoveDecisionV3Service(world, str(PLUGIN / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"))
    ex.bind_move(MoveDecisionRunnerV3(rest, world, md))

    p = (rest.state().get("meta") or {}).get("player") or {}
    print(f"[track] 起点 {p.get('location')}{(p.get('tile_x'), p.get('tile_y'))}", flush=True)
    t0 = time.time()
    res = ExecResult(mode="cross_map_then_track")
    ok = ex._track("npc", args.name, res, lambda s: print(f"  [track] {s}", flush=True))
    p2 = (rest.state().get("meta") or {}).get("player") or {}
    print(f"[track] ok={ok} 用时 {time.time() - t0:.0f}s 现在 {p2.get('location')}"
          f"{(p2.get('tile_x'), p2.get('tile_y'))}", flush=True)

    if ok:
        ack = rest.command("interact", {"npc": args.name}, timeout=120.0)
        print(f"[talk] {ack.get('ok')} {str(ack.get('result'))[:160]}", flush=True)
        time.sleep(1.0)
        menu = (rest.state().get("meta") or {}).get("menu") or {}
        print(f"[talk] 界面: {menu.get('type')} {str(menu.get('text'))[:80]}", flush=True)
        if menu.get("type") == "Dialogue":
            ack2 = rest.command("dialogue", {}, timeout=60.0)
            print(f"[talk] 推进对话: {ack2.get('ok')} {str(ack2.get('result'))[:100]}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
