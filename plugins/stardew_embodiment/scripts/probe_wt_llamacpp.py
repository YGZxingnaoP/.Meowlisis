# -*- coding: utf-8 -*-
"""直接打 llama-server，看 WT 这一请求的原始返回（排查 parse_error）。"""
import json
import sys
import time
import urllib.request

sys.path.insert(0, r"D:\.Meowlisis\plugins\stardew_embodiment")
from agent.rest_client import StardewRestClient
from agent.schemas_v2 import MacroPlanStep, TargetHint
from agent.world_data import WorldData
from agent.world_translator_v2 import GroundedWorldIndex, WorldTranslatorV2Service, WT_V2_SYSTEM_PROMPT

r = StardewRestClient()
meta = r.state().get("meta") or {}
p = meta.get("player") or {}
w = WorldData().load()
svc = WorldTranslatorV2Service(GroundedWorldIndex(w), endpoint_url="http://127.0.0.1:8089/v1/chat/completions")
step = MacroPlanStep(step_id="s", intent_text="去农场水边钓鱼 3 次", goal_type="location_activity",
                     target_hint=TargetHint(kind="water_shore", location_hint="Farm"))
wt_input = svc.build_input(step, str(p.get("location")),
                           (int(p.get("tile_x") or 0), int(p.get("tile_y") or 0)),
                           "sun", int((meta.get("game") or {}).get("time") or 600),
                           [i.get("name") for i in (meta.get("inventory") or [])], [], [],
                           {"free_slots": 5})
payload = {
    "model": "qwen3-1.7b-wt",
    "temperature": 0.0,
    "max_tokens": 384,
    "messages": [
        {"role": "system", "content": WT_V2_SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(wt_input, ensure_ascii=False)},
    ],
    "chat_template_kwargs": {"enable_thinking": False},
}
print("prompt chars:", len(payload["messages"][1]["content"]) + len(WT_V2_SYSTEM_PROMPT))
for label, body in (("with enable_thinking=false", payload),):
    t0 = time.time()
    req = urllib.request.Request("http://127.0.0.1:8089/v1/chat/completions",
                                 data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        resp = json.loads(urllib.request.urlopen(req, timeout=180).read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        print(label, "FAIL", exc)
        continue
    dt = time.time() - t0
    text = resp["choices"][0]["message"]["content"]
    print(f"=== {label}  {dt:.1f}s  finish={resp['choices'][0].get('finish_reason')} usage={resp.get('usage')}")
    print("raw[:300]:", text[:300].replace("\n", " "))
    print("raw[-200]:", text[-200:].replace("\n", " "))
