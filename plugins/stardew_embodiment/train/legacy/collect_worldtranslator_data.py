# -*- coding: utf-8 -*-
"""
WorldTranslator (1B SFT) 监督微调数据采集脚本 (对齐文档 §2.3.5)
按 6 大类别构造 (输入环境 JSON + current_focus) -> (严格校验后的标准输出 JSON)：
  1. general_map           普通地图环境整理
  2. multi_object_relation 多物体关系理解
  3. goal_filtering        目标相关信息筛选
  4. dynamic_entities      动态实体信息整理
  5. map_changes           地图变化理解
  6. malformed_data        异常及无效数据处理
"""
from __future__ import annotations

import argparse
import json
import random
from pathlib import Path
from typing import Any, Dict, List

CATEGORIES = (
    "general_map",
    "multi_object_relation",
    "goal_filtering",
    "dynamic_entities",
    "map_changes",
    "malformed_data",
)

SYSTEM_PROMPT = (
    "你是星露谷 WorldTranslator 环境转换模型。"
    "根据输入地图对象、动态实体与 current_focus，仅输出高相关对象的结构化 JSON。"
    "严禁编造不存在的 ID 或坐标；target_accessibility 必须固定为 \"unknown\"。"
)


def make_sample(category: str, idx: int, rng: random.Random) -> Dict[str, Any]:
    px, py = rng.randint(1, 5), rng.randint(1, 7)
    goal_pool = [
        ("collect_wood", "需要木材修鸡舍"),
        ("harvest_parsnip", "采收今天成熟的防风草"),
        ("revenge_green_slime", "寻找昨天在矿洞击倒我的绿史莱姆复仇"),
        ("gift_penny", "找到正在散步的潘妮送出甜瓜"),
    ]
    goal, reason = rng.choice(goal_pool)
    # 约 20% 生成困难负样本：场上没有满足状态的目标，模型必须诚实输出空数组 []，严禁硬凑幻觉
    is_hard_negative = (idx % 5 == 0) or (category == "malformed_data")

    objects: List[Dict[str, Any]] = [
        {
            "id": f"tree_{idx}_01",
            "type": "tree",
            "position": [rng.randint(6, 13), rng.randint(1, 8)],
            "state": "sapling" if is_hard_negative else "mature",
            "interactable": not is_hard_negative,
        },
        {
            "id": f"tree_{idx}_02",
            "type": "tree",
            "position": [rng.randint(5, 13), rng.randint(1, 8)],
            "state": "stump" if is_hard_negative else "sapling",
            "interactable": False,
        },
        {
            "id": f"crop_{idx}_03",
            "type": "crop",
            "position": [rng.randint(4, 12), rng.randint(2, 8)],
            "state": "growing" if is_hard_negative else "mature",
            "interactable": not is_hard_negative,
        },
        {
            "id": f"stone_{idx}_04",
            "type": "stone",
            "position": [px + 1, py],
            "state": "intact",
            "interactable": True,
        },
    ]
    # 异常数据样本注入越界/残缺噪音，训练模型将其自动忽略
    if category == "malformed_data":
        objects.append(
            {
                "id": "",
                "type": "crop",
                "position": [-5, 999],
                "state": "corrupted",
                "interactable": True,
            }
        )

    entities = []
    if not is_hard_negative and (category in ("dynamic_entities", "map_changes") or "slime" in goal or "penny" in goal):
        entities.append(
            {
                "id": "slime_green_01" if "slime" in goal else "npc_penny",
                "kind": "monster" if "slime" in goal else "npc",
                "name": "绿史莱姆" if "slime" in goal else "潘妮",
                "position": [rng.randint(8, 13), rng.randint(2, 8)],
                "state": "hostile" if "slime" in goal else "wandering",
            }
        )

    env_input = {
        "map": "mine_floor_5" if "slime" in goal else ("pelican_town" if "penny" in goal else "farm"),
        "player": {"position": [px, py]},
        "current_focus": {"goal": goal, "intent_reason": reason},
        "objects": objects,
        "dynamic_entities": entities,
    }

    relevant = []
    for o in objects:
        if not o.get("id") or o["position"][0] < 0 or o["position"][1] < 0:
            continue
        if "wood" in goal and o["type"] == "tree" and o["state"] == "mature":
            relevant.append(
                {
                    "id": o["id"],
                    "type": o["type"],
                    "position": o["position"],
                    "state": o["state"],
                    "relevance": "high",
                    "reason": f"成熟树木直接匹配目标 {goal}",
                }
            )
        elif "harvest" in goal and o["type"] == "crop" and o["state"] == "mature":
            relevant.append(
                {
                    "id": o["id"],
                    "type": o["type"],
                    "position": o["position"],
                    "state": o["state"],
                    "relevance": "high",
                    "reason": f"成熟作物直接匹配目标 {goal}",
                }
            )

    env_output = {
        "map": env_input["map"],
        "relevant_objects": relevant,
        "dynamic_entities_summary": [
            {
                "id": e["id"],
                "name": e["name"],
                "position": e["position"],
                "relation": "当前重点关注动态实体",
            }
            for e in entities
        ],
        "environment_summary": {
            "nearby_obstacles": 1,
            "target_accessibility": "unknown",
        },
    }

    return {
        "category": category,
        "is_hard_negative": is_hard_negative,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(env_input, ensure_ascii=False)},
            {"role": "assistant", "content": json.dumps(env_output, ensure_ascii=False)},
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, default=Path("datasets/worldtranslator_sft.jsonl"))
    parser.add_argument("--count", type=int, default=24000)
    args = parser.parse_args()

    args.out.parent.mkdir(parents=True, exist_ok=True)
    rng = random.Random(2026)
    with args.out.open("w", encoding="utf-8") as fp:
        for i in range(args.count):
            cat = CATEGORIES[i % len(CATEGORIES)]
            fp.write(json.dumps(make_sample(cat, i, rng), ensure_ascii=False) + "\n")
    print(f"WorldTranslator SFT 数据集生成完成：{args.out}（共 {args.count} 条）")


if __name__ == "__main__":
    main()
