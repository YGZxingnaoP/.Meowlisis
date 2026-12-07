# -*- coding: utf-8 -*-
"""验证「意图 → 原语」对齐守卫：四个典型意图各跑一次真实 WT。"""
import sys

sys.path.insert(0, r"D:\.Meowlisis\plugins\stardew_embodiment")

from agent.rest_client import StardewRestClient
from agent.schemas_v2 import MacroPlanStep, TargetHint
from agent.world_data import WorldData
from agent.world_translator_v2 import GroundedWorldIndex, WorldTranslatorV2Service

r = StardewRestClient()
meta = r.state().get("meta") or {}
p = meta.get("player") or {}
game = meta.get("game") or {}
w = WorldData().load()
svc = WorldTranslatorV2Service(GroundedWorldIndex(w),
                              endpoint_url="http://127.0.0.1:8089/v1/chat/completions")

cases = [
    ("背包满了，先去农场箱子存东西", "home"),
    ("回农舍整理背包", "home"),
    ("去农场水边钓鱼 3 次", "water_shore"),
    ("回家睡觉", "home"),
]
for intent, kind in cases:
    step = MacroPlanStep(step_id="s", intent_text=intent, goal_type="location_activity",
                         target_hint=TargetHint(kind=kind, location_hint="unknown"))
    out, rep = svc.ground_step(
        step, p.get("location"), (int(p.get("tile_x") or 0), int(p.get("tile_y") or 0)),
        "sun", int(game.get("time") or 600),
        [i.get("name") for i in (meta.get("inventory") or [])], [], [],
        extra_context={"free_slots": 0},
    )
    note = rep.errors[-1] if rep.errors else ""
    print(f"[{intent}] -> {out.arrival_action.primitive_cmd}@{out.destination.map_name} "
          f"valid={rep.valid} note={note}", flush=True)
