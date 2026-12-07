# -*- coding: utf-8 -*-
"""验证「白天不该睡」：给不同 clock/energy/free_slots 注入，看 sleep 会不会被改掉。

不依赖游戏当前时间，直接改 extra_context 注入 player_context 的值。
"""
import sys

sys.path.insert(0, r"D:\.Meowlisis\plugins\stardew_embodiment")

from agent.rest_client import StardewRestClient
from agent.schemas_v2 import MacroPlanStep, TargetHint
from agent.world_data import WorldData
from agent.world_translator_v2 import GroundedWorldIndex, WorldTranslatorV2Service

r = StardewRestClient()
meta = r.state().get("meta") or {}
p = meta.get("player") or {}
w = WorldData().load()
svc = WorldTranslatorV2Service(GroundedWorldIndex(w),
                              endpoint_url="http://127.0.0.1:8089/v1/chat/completions")

step = MacroPlanStep(step_id="s", intent_text="背包仅剩1格，先回家箱子存货", goal_type="return_and_rest",
                     target_hint=TargetHint(kind="home", location_hint="FarmHouse"))

cases = [
    ("白天 11:00 / 体力 209 / 满包", 1100, 209, 1),
    ("白天 11:00 / 体力 209 / 满包", 1100, 209, 0),
    ("傍晚 19:00 / 体力 150", 1900, 150, 2),
    ("深夜 21:00 / 体力 200", 2100, 200, 2),
    ("清晨 06:10 / 体力 35", 610, 35, 2),
]
for label, clock, energy, free in cases:
    out, rep = svc.ground_step(
        step, p.get("location"), (int(p.get("tile_x") or 0), int(p.get("tile_y") or 0)),
        "sun", clock,
        [i.get("name") for i in (meta.get("inventory") or [])], [], [],
        extra_context={"free_slots": free, "energy": energy},
    )
    note = " | ".join([e for e in rep.errors if "自动修复" in e])
    print(f"[{label}] -> {out.arrival_action.primitive_cmd}@{out.destination.map_name} "
          f"valid={rep.valid}  note={note}", flush=True)
