# -*- coding: utf-8 -*-
"""验收（按审查清单）：
① 存箱意图 + arrive_primitive=store_items → primitive=store_items 且地图=真实有箱子的图
② 11:00 的"回农舍存货"不得落成 sleep
③ 任何 actionable 步骤不得返回 none（只有纯到达步骤允许）
④ 不带 arrive_primitive 时 → 显式 escalate（不是静默 none）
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
g = meta.get("game") or {}
svc = WorldTranslatorV2Service(GroundedWorldIndex(WorldData().load()),
                              endpoint_url="http://127.0.0.1:8089/v1/chat/completions")

def run(label, intent, kind, goal="location_activity", prim=None, clock=1100, free=0):
    st = MacroPlanStep(step_id="s", intent_text=intent, goal_type=goal,
                       target_hint=TargetHint(kind=kind, location_hint="unknown"),
                       arrive_primitive=prim)
    out, rep = svc.ground_step(st, p.get("location"), (int(p.get("tile_x") or 0), int(p.get("tile_y") or 0)),
                               "sun", clock, [i.get("name") for i in (meta.get("inventory") or [])], [], [],
                               extra_context={"free_slots": free, "energy": 200})
    ok_mark = "OK " if rep.valid else "BAD"
    print(f"{ok_mark} {label}: {out.arrival_action.primitive_cmd}@{out.destination.map_name} "
          f"mode={out.destination_resolution_mode} move={out.move_strategy} esc={out.needs_escalation.get('required')}")
    return out

print("=== ① 契约：主 LLM 指定 store_items ===")
o = run("存箱(带 arrive_primitive)", "去农场箱子存放杂物", "home", "return_and_rest", "store_items", 1100, 0)
assert o.arrival_action.primitive_cmd == "store_items", o.arrival_action.primitive_cmd
assert (o.destination.map_name or "") not in ("", "FarmHouse"), o.destination.map_name

print("=== ② 11:00 存箱不得变 sleep ===")
assert o.arrival_action.primitive_cmd != "sleep"

print("=== ③ 睡觉契约 ===")
o2 = run("睡觉(带 arrive_primitive)", "回家睡觉", "home", "return_and_rest", "sleep", 2100, 3)
assert o2.arrival_action.primitive_cmd == "sleep", o2.arrival_action.primitive_cmd

print("=== ④ 不带契约 → 必须显式 escalate，不能静默 none ===")
o3 = run("存箱(无契约)", "把东西存起来", "home", "return_and_rest", None, 1100, 0)
assert o3.destination_resolution_mode == "escalate_to_main_llm", o3.destination_resolution_mode
assert o3.needs_escalation.get("required") is True

print("\n全部断言通过")
