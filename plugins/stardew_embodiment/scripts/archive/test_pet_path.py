# -*- coding: utf-8 -*-
"""按真实执行路径摸一次宠物：_track 追到旁边 → _run_primitive(pet_animal)。

用于验证坐标刷新 + 重试是否生效（不再用陈旧坐标 interact）。
"""
import sys

sys.path.insert(0, r"D:\.Meowlisis\plugins\stardew_embodiment")

from agent.executor_v2 import ExecResult, StardewExecutorV2
from agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service
from agent.rest_client import StardewRestClient
from agent.schemas_v2 import ArrivalActionSpec, DestinationSpec, WTOutputV2
from agent.world_data import WorldData

r = StardewRestClient()
w = WorldData().load()
md = MoveDecisionV3Service(w, r"D:\.Meowlisis\plugins\stardew_embodiment\checkpoints\movedecision_v3\movedecision_2d.onnx")
ex = StardewExecutorV2(r, w)
ex.bind_move(MoveDecisionRunnerV3(r, w, md))

pets = r.npcs_and_pets().get("pets") or []
pet = pets[0]
name = str(pet.get("name"))
print(f"宠物 {name} @ {pet.get('map')} {pet.get('position')}", flush=True)

res = ExecResult(mode="exact_local_entity")
ok = ex._track("pet", name, res, lambda s: print("  [track]", s, flush=True))
print("track ->", ok, flush=True)

wt = WTOutputV2(
    schema_version=2, map=str(pet.get("map") or "Farm"),
    destination_resolution_mode="exact_local_entity",
    semantic_intent={"intent_type": "entity_interaction", "target": name, "summary": "摸摸宠物"},
    destination=DestinationSpec(map_name=str(pet.get("map") or "Farm"), area_type="home", target_tile=None),
    move_strategy="none",
    arrival_action=ArrivalActionSpec(execution_owner="local_primitive", primitive_cmd="pet_animal",
                                     primitive_args={}, repeat_budget=1),
    relevant_objects=[], dynamic_entities_summary=[],
    environment_summary={"target_accessibility": "unknown"},
    needs_escalation={"required": False, "reason": ""},
)
ok2 = ex._run_primitive(wt, None, res, lambda s: print("  [prim]", s, flush=True), target_name=name)
print("pet_animal ->", ok2, "|", res.message[:200], flush=True)
