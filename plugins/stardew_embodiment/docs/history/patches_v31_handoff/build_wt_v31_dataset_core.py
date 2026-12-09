#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""patches_v31/build_wt_v31_dataset_core.py
WT v3.1 全维度覆盖核心构建模块（直接修复 d224ed6 build_wt_v3_dataset.py 的 6 大数据缺陷）：
  1. 覆盖全部 19 种 target_hint.kind（补齐 forage/animal/mine/machine/tv/shop/festival）；
  2. 覆盖全部 21 种 primitive_cmd（拆分 harvest/water_crops/plant_seeds/till_area、
     enter_mine/descend_mine、store_items/tidy_backpack、use_tool、collect_forage）；
  3. 覆盖全部 4 种 destination_resolution_mode（补齐 ≥10% search_candidates_unknown_location）；
  4. 30% 显式可达 location_hint 正样本 + 5% 不可达 location_hint 冲突升级样本；
  5. 完整负样本与动态上下文（4 类缺工具、shop/festival、满包、低体力、复杂剧情升级）；
  6. 25% 真实非空 relevant_objects/dynamic_entities_summary + 按 scenario 哈希防泄露切分。
"""
from __future__ import annotations

import hashlib
import random
from typing import Any, Dict, List, Optional, Tuple

from agent.grounding.wt_taxonomy import LOCAL_PRIMITIVES, VALID_TARGET_KINDS
from agent.schemas_v2 import ArrivalActionSpec, DestinationSpec, SearchCandidate, WTOutputV2

# 1. 全量 21 个原语与 19 种 target_hint.kind 配额表（总计 36,000 条，无一为 0）
V31_SUBTASK_QUOTAS: List[Dict[str, Any]] = [
    # --- 资源采集与清理 ---
    {"family": "chop_tree", "kind": "tree", "primitive": "chop_tree", "quota": 2400},
    {"family": "clear_area", "kind": "tree", "primitive": "use_tool", "quota": 500},
    {"family": "mine_rock", "kind": "rock", "primitive": "mine_rock", "quota": 1800},
    {"family": "mine_rock", "kind": "mine", "primitive": "enter_mine", "quota": 900},
    {"family": "mine_rock", "kind": "mine", "primitive": "descend_mine", "quota": 800},
    {"family": "clear_area", "kind": "debris", "primitive": "clear_area", "quota": 1900},
    # --- 巡游与拾荒（explore 总占比严格压在 7.5% 以内） ---
    {"family": "explore", "kind": "exploration", "primitive": "explore", "quota": 1500},
    {"family": "explore", "kind": "forage", "primitive": "collect_forage", "quota": 1100},
    # --- 水域：钓鱼 vs 水壶灌水（强对比） ---
    {"family": "fish", "kind": "water_shore", "primitive": "fish", "quota": 2600},
    {"family": "refill_can", "kind": "water_source", "primitive": "refill_can", "quota": 2000},
    # --- 农活：同 kind="crop" 下 4 个子原语靠 intent_text 语义解耦（打破捷径！） ---
    {"family": "crop_work", "kind": "crop", "primitive": "harvest", "quota": 1100},
    {"family": "crop_work", "kind": "crop", "primitive": "water_crops", "quota": 1100},
    {"family": "crop_work", "kind": "crop", "primitive": "plant_seeds", "quota": 900},
    {"family": "crop_work", "kind": "crop", "primitive": "till_area", "quota": 900},
    # --- 宠物与农场动物（含未知位置巡检模式） ---
    {"family": "pet_animal", "kind": "pet", "primitive": "pet_animal", "quota": 1800},
    {"family": "pet_animal", "kind": "animal", "primitive": "pet_animal", "quota": 1100},
    # --- 交互：NPC / 机器 / 电视 ---
    {"family": "npc_interact", "kind": "npc", "primitive": "interact", "quota": 2500},
    {"family": "npc_interact", "kind": "machine", "primitive": "interact", "quota": 800},
    {"family": "npc_interact", "kind": "tv", "primitive": "interact", "quota": 700},
    # --- 经济与收纳：发货箱 / 存箱 / 整理背包 ---
    {"family": "ship_items", "kind": "shipping_bin", "primitive": "ship_items", "quota": 2200},
    {"family": "store_items", "kind": "chest", "primitive": "store_items", "quota": 1600},
    {"family": "store_items", "kind": "chest", "primitive": "tidy_backpack", "quota": 1100},
    # --- 回家睡觉 + 专项复杂升级（shop / festival / 缺工具 / 满包 / 攻略任务） ---
    {"family": "home_and_escalate", "kind": "home", "primitive": "sleep", "quota": 2100},
    {"family": "home_and_escalate", "kind": "shop", "primitive": "none", "quota": 1400, "force_escalate": "商店买卖需要打开 ShopMenu，由主 LLM 决策购买清单"},
    {"family": "home_and_escalate", "kind": "festival", "primitive": "none", "quota": 1200, "force_escalate": "节日活动与剧情交互归主 LLM 接管"},
]


def assert_full_taxonomy_covered() -> None:
    """启动构建前硬断言：19 种 target_hint.kind 与 21 种 primitive_cmd 全部在配额表内。"""
    covered_kinds = {item["kind"] for item in V31_SUBTASK_QUOTAS}
    covered_prims = {item["primitive"] for item in V31_SUBTASK_QUOTAS}
    missing_kinds = sorted(VALID_TARGET_KINDS - covered_kinds)
    missing_prims = sorted(LOCAL_PRIMITIVES - covered_prims)
    if missing_kinds or missing_prims:
        raise RuntimeError(f"v3.1 配额表不完整！缺失 kind={missing_kinds}, 缺失 primitive={missing_prims}")


def sample_dynamic_player_context(
    kind: str,
    primitive: str,
    cur_map: str,
    base_tools: List[str],
    rng: random.Random,
    scenario_weather: Optional[str] = None,
) -> Tuple[List[str], Dict[str, Any], str]:
    """生成真实动态上下文（打破死常量），并按 10% 概率制造 4 类真实缺工具升级样本。"""
    tools = list(base_tools)
    tool_drop_map = {
        "chop_tree": "斧",
        "mine_rock": "镐",
        "fish": "鱼竿",
        "refill_can": "喷壶",
    }
    if primitive in tool_drop_map and rng.random() < 0.10:
        token = tool_drop_map[primitive]
        tools = [t for t in tools if token not in t]

    weather = scenario_weather or rng.choice(["sun", "sun", "rain"])
    free_slots = 0 if (kind in ("tree", "rock", "forage", "water_shore") and rng.random() < 0.05) else rng.randint(4, 28)
    energy = rng.randint(15, 265)
    health = rng.randint(25, 100) if cur_map.startswith(("Mine", "UndergroundMine")) else 100
    is_festival = kind == "festival" or rng.random() < 0.03

    extra = {
        "has_rod": any("鱼竿" in t for t in tools),
        "money": rng.choice([80, 350, 1200, 3800, 9500]),
        "energy": energy,
        "max_energy": 270,
        "health": health,
        "max_health": 100,
        "free_slots": free_slots,
        "is_festival": is_festival,
        "in_mine": cur_map.startswith(("Mine", "UndergroundMine")),
    }
    return tools, extra, weather


def build_search_candidates_gold(
    cur_map: str,
    kind: str,
    primitive: str,
    intent_text: str,
    candidates: List[Dict[str, Any]],
    obstacles: int,
) -> WTOutputV2:
    """补齐 d224ed6 缺失的第 4 种解析模式：search_candidates_unknown_location。"""
    sc = [
        SearchCandidate(
            map_name=str(c["map_name"]),
            area_type=str(c.get("area_type") or ("pet_area" if kind in ("pet", "animal") else "npc_area")),
            target_tile=tuple(c["target_tile"]) if c.get("target_tile") else None,
            reason=str(c.get("reason") or "按日程/天气候选顺序巡检"),
            confidence=float(c.get("confidence", 0.65)),
        )
        for c in candidates[:4]
    ]
    top = sc[0]
    return WTOutputV2(
        schema_version=3,
        map=cur_map,
        destination_resolution_mode="search_candidates_unknown_location",
        semantic_intent={"intent_type": kind, "target": kind, "summary": intent_text},
        destination=DestinationSpec(
            map_name=top.map_name,
            area_type=top.area_type,
            target_tile=top.target_tile,
            search_candidates=sc,
        ),
        move_strategy="cross_map_then_track" if top.map_name != cur_map else "track_entity",
        arrival_action=ArrivalActionSpec(
            execution_owner="local_primitive",
            primitive_cmd=primitive,
            primitive_args={},
        ),
        relevant_objects=[],
        dynamic_entities_summary=[],
        environment_summary={"nearby_obstacles": obstacles, "target_accessibility": "unknown"},
        needs_escalation={"required": False, "reason": ""},
    )


def pick_real_local_objects(wt_input: Dict[str, Any], kind: str, rng: random.Random) -> List[Dict[str, Any]]:
    """对 25% 本地样本填充来自 local_snapshot 的真实对象 ID（绝不编造，教会模型读快照）。"""
    if rng.random() > 0.25:
        return []
    objs = list((wt_input.get("local_snapshot") or {}).get("objects") or [])
    picked: List[Dict[str, Any]] = []
    for o in objs:
        oid = str(o.get("id") or "")
        pos = o.get("position")
        if not oid or not isinstance(pos, (list, tuple)) or len(pos) != 2:
            continue
        picked.append({
            "id": oid,
            "type": str(o.get("type") or kind),
            "position": [int(pos[0]), int(pos[1])],
            "reason": "局部快照真实相关目标",
        })
        if len(picked) >= 3:
            break
    return picked


def stable_phrase_split(map_name: str, scenario_id: str, intent_text: str, test_maps: set, val_maps: set) -> str:
    """按 scenario_id + 归一化意图短语指纹分桶切分，彻底替代 idx % 10 杜绝同句型泄露。"""
    if map_name in test_maps:
        return "test"
    if map_name in val_maps:
        return "val"
    key = f"{scenario_id}::{intent_text[:8]}".encode("utf-8")
    bucket = int(hashlib.md5(key).hexdigest()[:8], 16) % 100
    if bucket >= 90:
        return "test"
    if bucket >= 80:
        return "val"
    return "train"
