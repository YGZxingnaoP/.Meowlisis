# -*- coding: utf-8 -*-
"""实测主 LLM 与 WT 的输入规模（字符 / 估算 token），用于估算每日成本。

    python scripts/measure_prompt_cost.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.rest_client import StardewRestClient  # noqa: E402
from agent.world_data import WorldData  # noqa: E402
from agent.world_translator_v2 import GroundedWorldIndex, WorldTranslatorV2Service  # noqa: E402
from agent.schemas_v2 import MacroPlanStep, TargetHint  # noqa: E402


def tok_est(text: str) -> int:
    """粗估 token：中文约 1 字 0.6 token，ASCII 约 4 字符 1 token。"""
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return int(cjk * 0.6 + other / 4)


def main() -> int:
    world = WorldData().load()
    try:
        state = StardewRestClient().state()
        meta = state.get("meta") or {}
        source = "live"
    except Exception:  # noqa: BLE001 - 游戏没开时用代表性假数据，规模一致
        meta = {
            "player": {"location": "Farm", "tile_x": 64, "tile_y": 15, "energy": 220, "health": 100,
                       "money": 1850},
            "game": {"time": 900, "season": "fall", "day": 3, "raining": False},
            "inventory": [{"display": n} for n in
                          ["斧头", "锄头", "喷壶（水 40/40）", "十字镐", "镰刀", "竹鱼竿", "生锈的剑",
                           "野山葵", "石头", "木材", "纤维", "煤炭"]],
            "npcs": [{"name": "Penny"}, {"name": "Lewis"}],
            "menu": {},
        }
        source = "synthetic"
    print(f"[state] {source}")

    # 复刻 controller 的 state brief（字段与 _state_brief 一致的最小集合）
    player = meta.get("player") or {}
    game = meta.get("game") or {}
    brief = {
        "location": player.get("location"),
        "position": [player.get("tile_x"), player.get("tile_y")],
        "clock": game.get("time"),
        "season": game.get("season"),
        "day": game.get("day"),
        "weather": "rain" if game.get("raining") else "sun",
        "energy": player.get("energy"),
        "health": player.get("health"),
        "money": (meta.get("player") or {}).get("money"),
        "inventory": [i.get("display") for i in (meta.get("inventory") or [])][:12],
        "nearby_npcs": [n.get("name") for n in (meta.get("npcs") or [])][:6],
        "menu": (meta.get("menu") or {}).get("type"),
    }
    system = (
        "你是星露谷数字人的主决策 LLM。只输出严格 JSON（MacroPlanResponse）："
        '{"mode":"macro_plan|complex_ui_action|wait","thought":"...","mood":"...","plan_steps":['
        '{"step_id":"s1","intent_text":"动词+目标对象+行动意图（如 去找到小猫并摸摸它 / 去河边钓鱼 5 次）",'
        '"goal_type":"location_activity|entity_interaction|area_exploration|return_and_rest",'
        '"target_hint":{"kind":"pet|npc|animal|water_shore|mine|shop|crop|forage|festival|home|exploration",'
        '"name":"实体名或null","location_hint":"unknown 或真实地图名"},'
        '"priority":1,"stop_condition":"action_completed"}]}'
        "规则：最多 5 步；严禁输出网格坐标；不知道在哪就填 location_hint=unknown；"
        "复杂界面（对话选项/商店/取名/节日/战斗）用 mode=complex_ui_action 并在 complex_action 指定 cmd/args；"
        "没想好就 mode=wait。"
    )
    user = {"state": brief, "memory": [], "user_intent": "随便玩玩", "interrupt_reason": "",
            "recent_results": []}
    user_json = json.dumps(user, ensure_ascii=False)
    print("=== 主 LLM（每次宏计划）===")
    print(f"system {len(system)} 字符 ≈ {tok_est(system)} tok")
    print(f"user   {len(user_json)} 字符 ≈ {tok_est(user_json)} tok")
    print(f"合计输入 ≈ {tok_est(system) + tok_est(user_json)} tok")

    # 典型输出：3 步计划
    out = json.dumps({
        "mode": "macro_plan", "thought": "先去河边钓鱼，然后回家睡觉", "mood": "平静",
        "plan_steps": [
            {"step_id": f"s{i}", "intent_text": "去河边钓鱼 5 次", "goal_type": "location_activity",
             "target_hint": {"kind": "water_shore", "name": None, "location_hint": "unknown"},
             "priority": 1, "stop_condition": "action_completed"} for i in range(1, 4)],
    }, ensure_ascii=False)
    print(f"典型输出({len(out)} 字符) ≈ {tok_est(out)} tok")

    # WT v2 输入规模（本地模型，不计费，但量级要看清）
    index = GroundedWorldIndex(world)
    svc = WorldTranslatorV2Service(index, endpoint_url=None)
    step = MacroPlanStep(step_id="s1", intent_text="去河边钓鱼 5 次", goal_type="location_activity",
                         target_hint=TargetHint(kind="water_shore", name=None, location_hint="unknown"))
    wt_input = svc.build_input(
        step, str(player.get("location") or ""), (int(player.get("tile_x") or 0), int(player.get("tile_y") or 0)),
        "sun", int(game.get("time") or 600), [i.get("display") for i in (meta.get("inventory") or [])],
        [], [],
    )
    wt_json = json.dumps(wt_input, ensure_ascii=False)
    print("\n=== WT v2（本地 1.7B，不计费）===")
    print(f"输入 {len(wt_json)} 字符 ≈ {tok_est(wt_json)} tok；输出 ≈ 400-700 tok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
