# -*- coding: utf-8 -*-
"""对照 implementation_plan.md 复核：WT 现在能不能自由选原语（不再被我强制改写）。"""
import sys

sys.path.insert(0, r"D:\.Meowlisis\plugins\stardew_embodiment")

from agent.rest_client import StardewRestClient
from agent.schemas_v2 import MacroPlanStep, TargetHint
from agent.world_data import WorldData
from agent.world_translator_v2 import GroundedWorldIndex, WorldTranslatorV2Service

r = StardewRestClient()
meta = r.state().get("meta") or {}
p = meta.get("player") or {}
g = meta.get("game") or {}
w = WorldData().load()
svc = WorldTranslatorV2Service(GroundedWorldIndex(w),
                              endpoint_url="http://127.0.0.1:8089/v1/chat/completions")

cases = [
    ("去农场水边钓鱼", "water_shore", None),
    ("去找 Pierre 聊两句", "npc", "Pierre"),
    ("去砍那棵橡树", "exploration", None),
    ("去矿洞挖矿", "mine", None),
    ("回家睡觉", "home", None),
]
for intent, kind, name in cases:
    step = MacroPlanStep(step_id="s", intent_text=intent, goal_type="location_activity",
                         target_hint=TargetHint(kind=kind, name=name, location_hint="unknown"))
    out, rep = svc.ground_step(step, p.get("location"), (int(p.get("tile_x") or 0), int(p.get("tile_y") or 0)),
                               "sun", int(g.get("time") or 600),
                               [i.get("name") for i in (meta.get("inventory") or [])], [], [],
                               extra_context={"free_slots": 5, "energy": 200})
    note = [e for e in rep.errors if "自动修复" in e]
    print(f"[{intent}] -> {out.arrival_action.primitive_cmd}@{out.destination.map_name} "
          f"valid={rep.valid} note={'; '.join(note)[:80]}", flush=True)
