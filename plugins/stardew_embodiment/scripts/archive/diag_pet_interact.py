# -*- coding: utf-8 -*-
"""诊断「摸猫卡住 / 猫在床上的时候摸不到」：

1) 打印宠物真实位置、该格是否可站、是否有 character
2) 分别试 interact(x,y) 与 interact(npc=名字)，看 Mod 的原话
"""
import sys

sys.path.insert(0, r"D:\.Meowlisis\plugins\stardew_embodiment")

from agent.rest_client import StardewRestClient
from agent.world_data import WorldData

r = StardewRestClient()
st = r.state()
meta = st.get("meta") or {}
p = meta.get("player") or {}
print("玩家:", p.get("location"), (p.get("tile_x"), p.get("tile_y")))

data = r.npcs_and_pets()
pets = data.get("pets") or []
print("宠物列表:", [(x.get("name"), x.get("map"), x.get("position")) for x in pets])

if not pets:
    print("没有宠物数据，结束")
    raise SystemExit(0)

pet = pets[0]
name = str(pet.get("name") or "")
pos = pet.get("position") or [0, 0]
pmap = str(pet.get("map") or "")
print(f"目标宠物 {name} @ {pmap} {tuple(pos)}")

if pmap and pmap != p.get("location"):
    print(f"宠物不在当前地图（玩家在 {p.get('location')}），需要先跨图")
    raise SystemExit(0)

w = WorldData().load()
payload = r.location(pmap) or {}
print("地图尺寸:", payload.get("width"), "x", payload.get("height"))
print("该格 objects:", [o.get("name") for o in (payload.get("objects") or [])
                       if (int(o.get("x") or -1), int(o.get("y") or -1)) == (int(pos[0]), int(pos[1]))])
print("该格 furniture:", [f.get("name") for f in (payload.get("furniture") or [])
                          if f.get("left", 0) <= pos[0] <= f.get("right", -1)
                          and f.get("top", 0) <= pos[1] <= f.get("bottom", -1)])
print("该格 characters:", [c.get("name") for c in (payload.get("characters") or [])
                           if (int(c.get("x") or -1), int(c.get("y") or -1)) == (int(pos[0]), int(pos[1]))])

print("\n--- interact(x,y) ---")
a1 = r.command("interact", {"x": int(pos[0]), "y": int(pos[1])}, timeout=120.0)
print(a1.get("ok"), str(a1.get("result"))[:220])

print("\n--- interact(npc=名字) ---")
a2 = r.command("interact", {"npc": name}, timeout=120.0)
print(a2.get("ok"), str(a2.get("result"))[:220])
