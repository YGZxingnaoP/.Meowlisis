# -*- coding: utf-8 -*-
"""证明「背包/清空物品栏」这条链路的责任划分，全部用真实数据，不造假。

跑法：
    python scripts/prove_backpack_ownership.py
输出四段：
  1) 当前真实背包占用（/state）
  2) 主 LLM 决策简报里是否真的带 free_slots
  3) WT 模型在 free_slots=0 时是否真的升级（真实调用本地 8089）
  4) 执行器原语白名单里有哪些背包相关原语
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.executor_v2 import PRIMITIVE_TO_TOOL  # noqa: E402
from agent.rest_client import StardewRestClient  # noqa: E402
from agent.schemas_v2 import MacroPlanStep, TargetHint  # noqa: E402
from agent.world_data import WorldData  # noqa: E402
from agent.world_translator_v2 import GroundedWorldIndex, WorldTranslatorV2Service  # noqa: E402


def main() -> int:
    rest = StardewRestClient()
    meta = rest.state().get("meta") or {}
    player = meta.get("player") or {}
    used = int(player.get("used_slots") or 0)
    total = int(player.get("inventory_slots") or 36)
    inv = [str(i.get("name") or "") for i in (meta.get("inventory") or []) if i.get("name")]

    print("=== 1) 当前真实背包 ===")
    print(f"  位置 {player.get('location')} 已用 {used}/{total} 格，空位 {max(0, total - used)}")
    print(f"  内容: {', '.join(inv[:14])}{' …' if len(inv) > 14 else ''}")

    print("\n=== 2) 主 LLM 简报字段（agent_controller._state_brief 实际输出）===")
    from agent.agent_controller import StardewAgentController

    class _Ctl(StardewAgentController):
        def __init__(self, rest_client):  # 只为了调 _state_brief，不启动循环
            self.rest = rest_client
            self.world = None
            self.state = None
            self.macro_queue = []
            self.macro_index = 0
            self.last_escalation = ""
            self.interrupted_task = None
            self.ledger = type("L", (), {"summary": lambda self: {}})()

    ctl = _Ctl(rest)
    brief = ctl._state_brief()
    keys = [k for k in ("location", "free_slots", "inventory", "clock", "weather") if k in brief]
    print("  实际键:", keys)
    print("  " + json.dumps({k: brief.get(k) for k in keys}, ensure_ascii=False)[:400])

    print("\n=== 3) WT 在 free_slots=0 时的真实输出 ===")
    world = WorldData().load()
    index = GroundedWorldIndex(world)
    svc = WorldTranslatorV2Service(index, endpoint_url="http://127.0.0.1:8089/v1/chat/completions",
                                   model_name="qwen3-1.7b-wt")
    step = MacroPlanStep(step_id="s1", intent_text="去农场砍 3 棵树",
                         goal_type="location_activity",
                         target_hint=TargetHint(kind="tree", location_hint="Farm"))
    loc = str(player.get("location") or "Farm")
    pos = (int(player.get("tile_x") or 0), int(player.get("tile_y") or 0))
    payload = world.map_payload(loc) or {}
    local_objects = [{"id": f"obj:{o.get('name')}", "name": o.get("name"), "x": o.get("x"), "y": o.get("y")}
                     for o in (payload.get("objects") or [])[:20]]
    out, report = svc.ground_step(step, loc, pos, "sun", 900, inv, local_objects, [],
                                  extra_context=None)
    print(f"  真实背包（{max(0, total - used)} 空位）→ 四态={out.destination_resolution_mode} "
          f"升级={out.needs_escalation.get('required')} 原因={str(out.needs_escalation.get('reason'))[:60]}")
    print(f"  mode={svc.last_mode} valid={report.valid}")

    forced = {"free_slots": 0}
    step2 = MacroPlanStep(step_id="s2", intent_text="再去河边钓鱼 3 次",
                          goal_type="location_activity",
                          target_hint=TargetHint(kind="water_shore", location_hint="unknown"))
    out2, rep2 = svc.ground_step(step2, loc, pos, "sun", 900, inv, local_objects, [],
                                 extra_context=forced)
    print(f"  强制 free_slots=0 → 四态={out2.destination_resolution_mode} "
          f"升级={out2.needs_escalation.get('required')} 原因={str(out2.needs_escalation.get('reason'))[:70]}")
    print(f"  mode={svc.last_mode} valid={rep2.valid}")

    print("\n=== 4) 执行器背包相关原语 ===")
    keys = [k for k in PRIMITIVE_TO_TOOL if k in ("store_items", "ship_item", "sell", "tidy_backpack", "clear_area")]
    for k in sorted(keys):
        print(f"  {k:16s} -> 工具 {PRIMITIVE_TO_TOOL[k]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
