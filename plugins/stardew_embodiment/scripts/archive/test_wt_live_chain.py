# -*- coding: utf-8 -*-
"""端到端真机链路：本地 WT 服务接地 → 执行器真的把角色带过去并干活。

与插件生产链路同一套组件：
  WorldTranslatorV2Service(endpoint_url=本地 8089) → TravelMD + MoveDecision → Mod 原语

    python scripts/test_wt_live_chain.py --intent "去河边钓鱼 3 次" --kind water_shore
    python scripts/test_wt_live_chain.py --intent "去找 Penny 说话" --kind npc --name Penny
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service  # noqa: E402
from agent.rest_client import StardewRestClient, StardewRestError  # noqa: E402
from agent.schemas_v2 import MacroPlanStep, TargetHint  # noqa: E402
from agent.travel_md import TravelMD  # noqa: E402
from agent.world_data import WorldData  # noqa: E402
from agent.world_translator_v2 import GroundedWorldIndex, WorldTranslatorV2Service  # noqa: E402

SAVE = "Test_453649310"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--endpoint", default="http://127.0.0.1:8089/v1")
    ap.add_argument("--intent", default="去河边钓鱼 3 次")
    ap.add_argument("--kind", default="water_shore")
    ap.add_argument("--name", default=None)
    ap.add_argument("--execute", action="store_true", help="接地后真的执行（跨图+走过去+原语）")
    args = ap.parse_args()

    rest = StardewRestClient()
    if not rest.ping().get("save"):
        rest.load(SAVE)
        for _ in range(40):
            try:
                if rest.state().get("ready"):
                    break
            except StardewRestError:
                pass
            time.sleep(1.0)
    meta = rest.state().get("meta") or {}
    player = meta.get("player") or {}
    game = meta.get("game") or {}
    loc = str(player.get("location") or "")
    pos = (int(player.get("tile_x") or 0), int(player.get("tile_y") or 0))
    inv = [str(i.get("name") or "") for i in (meta.get("inventory") or []) if i.get("name")]
    weather = "rain" if game.get("raining") else ("snow" if game.get("snowing") else "sun")
    clock = int(game.get("time") or 600)
    print(f"[live] {loc} {pos} clock={clock} weather={weather}")

    world = WorldData().load()
    index = GroundedWorldIndex(world)
    svc = WorldTranslatorV2Service(index, endpoint_url=args.endpoint, model_name="qwen3-1.7b-wt")
    step = MacroPlanStep(step_id="s1", intent_text=args.intent, goal_type="location_activity",
                         target_hint=TargetHint(kind=args.kind, name=args.name, location_hint="unknown"))
    payload = world.map_payload(loc) or {}
    local_objects = []
    for obj in (payload.get("objects") or [])[:40]:
        local_objects.append({"id": f"obj:{obj.get('name')}", "name": obj.get("name"),
                              "x": obj.get("x"), "y": obj.get("y")})
    local_entities = [{"id": f"npc:{n.get('name')}", "name": n.get("name"), "x": n.get("x"), "y": n.get("y")}
                      for n in (meta.get("npcs") or [])]

    t0 = time.time()
    free_slots = max(0, int(player.get("inventory_slots") or 36) - int(player.get("used_slots") or 0))
    out, report = svc.ground_step(step, loc, pos, weather, clock, inv, local_objects, local_entities,
                                  extra_context={"free_slots": free_slots})
    el = time.time() - t0
    print(f"[wt] {el:.1f}s mode={svc.last_mode} valid={report.valid} free_slots={free_slots}")
    if not report.valid:
        print("[wt] 校验失败:", report.errors[:3])
    print(f"[wt] 四态={out.destination_resolution_mode} 目的地={out.destination.map_name} "
          f"tile={out.destination.target_tile} 策略={out.move_strategy}")
    print(f"[wt] 到达动作={out.arrival_action.primitive_cmd}({out.arrival_action.execution_owner}) "
          f"需升级={out.needs_escalation.get('required')}")

    if not args.execute:
        print("[live] 未执行（加 --execute 真机跑）")
        return 0

    # 走生产执行器（它内置：跨图、宠物实时坐标追踪、钓点修复、原语分发、升级判定）
    from agent.executor_v2 import StardewExecutorV2

    md = MoveDecisionV3Service(world, str(PLUGIN / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"))
    runner = MoveDecisionRunnerV3(rest, world, md)
    executor = StardewExecutorV2(rest, world)
    executor.bind_move(runner)
    res = executor.execute(out, step, on_progress=lambda s: print(f"  [exec] {s}"))
    print(f"[exec] ok={res.ok} mode={res.mode} action={res.action} steps={res.steps}")
    print(f"[exec] message={res.message[:200]}")
    if res.needs_escalation:
        print(f"[exec] 需主 LLM 接管：{res.escalation_reason[:200]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
