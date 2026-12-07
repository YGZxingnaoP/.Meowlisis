# -*- coding: utf-8 -*-
"""跨图到宠物所在地图后，诊断交互可行性并尝试真正摸一次。"""
import sys
import time

sys.path.insert(0, r"D:\.Meowlisis\plugins\stardew_embodiment")

from agent.executor_v2 import ExecResult, StardewExecutorV2
from agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service
from agent.rest_client import StardewRestClient
from agent.world_data import WorldData

r = StardewRestClient()
w = WorldData().load()
md = MoveDecisionV3Service(w, r"D:\.Meowlisis\plugins\stardew_embodiment\checkpoints\movedecision_v3\movedecision_2d.onnx")
ex = StardewExecutorV2(r, w)
ex.bind_move(MoveDecisionRunnerV3(r, w, md))

data = r.npcs_and_pets()
pets = data.get("pets") or []
pet = pets[0]
name, pmap, pos = str(pet.get("name")), str(pet.get("map")), list(pet.get("position") or [0, 0])
print(f"宠物 {name} @ {pmap} {tuple(pos)}", flush=True)

p = (r.state().get("meta") or {}).get("player") or {}
if p.get("location") != pmap:
    print(f"跨图 {p.get('location')} -> {pmap}", flush=True)
    print(ex.travel_md.travel(pmap), flush=True)

payload = r.location(pmap) or {}
w_, h_ = int(payload.get("width") or 0), int(payload.get("height") or 0)
print("地图", w_, "x", h_, flush=True)
print("该格 objects:", [o.get("name") for o in (payload.get("objects") or [])
                       if (int(o.get("x") or -1), int(o.get("y") or -1)) == (int(pos[0]), int(pos[1]))], flush=True)
print("该格 characters:", [c.get("name") for c in (payload.get("characters") or [])
                           if (int(c.get("x") or -1), int(c.get("y") or -1)) == (int(pos[0]), int(pos[1]))], flush=True)
print("该格 furniture:", [f.get("name") for f in (payload.get("furniture") or [])
                          if f.get("left", 0) <= pos[0] <= f.get("right", -1)
                          and f.get("top", 0) <= pos[1] <= f.get("bottom", -1)], flush=True)

stand = ex._adjacent_stand(pmap, (int(pos[0]), int(pos[1])))
print("算出的站位:", stand, flush=True)
if stand:
    res = ExecResult(mode="exact_local_entity")
    ok = ex._walk_to(stand, res, lambda s: print("  [walk]", s, flush=True))
    print("走到站位:", ok, res.message[:100], flush=True)
    p2 = (r.state().get("meta") or {}).get("player") or {}
    print("现在:", p2.get("location"), (p2.get("tile_x"), p2.get("tile_y")), flush=True)

for args in ({"x": int(pos[0]), "y": int(pos[1])}, {"npc": name}):
    a = r.command("interact", args, timeout=120.0)
    print(f"interact{args} ->", a.get("ok"), str(a.get("result"))[:200], flush=True)
    time.sleep(0.5)
