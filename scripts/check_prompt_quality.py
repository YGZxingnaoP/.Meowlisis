# -*- coding: utf-8 -*-
"""检查给 Gemini 的方案提示词是否完整、是否在偷偷允许捷径。

用法：
    runtime\\311\\python.exe scripts\\check_prompt_quality.py ^
      "工作流程解析/docs/PROMPT_Gemini_星露谷数字人重构方案_2026-12-06.md"

只有总分 = 1.0（所有硬项通过）才退出 0；否则打印缺失项并退出 1。
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

# (id, 权重, 说明, 必须出现的正则；任意一个匹配即可)
CHECKS = [
    ("forbid_astar_semantic", 3, "禁止把 A* 当语义目的地",
     r"禁止把\s*A\*?\s*当作语义目的地|A\*?\s*只.*全局.*不.*语义|禁止用\s*A\*?\s*替代.*目的地"),
    ("forbid_normalization", 3, "禁止用 normalization 补丁代替 schema",
     r"禁止用\s*normalization|normalization\s*只能.*记录|不得用\s*normalization.*兜底"),
    ("forbid_52_tools", 2, "禁止把 52 个动作重新暴露给 LLM 逐步选择",
     r"禁止.*52\s*个动作.*重新|不得.*52\s*个动作.*LLM"),
    ("52_actions_kept", 3, "52 个动作必须保留为执行原语，不是删除",
     r"52\s*个动作.*(保留|继续|执行原语)|不是.*减少.*动作|减少.*LLM.*不是.*动作"),
    ("forbid_bigger_model_only", 2, "禁止只建议更大模型/更多算力",
     r"禁止.*更大模型.*唯一|不得.*更多算力.*唯一|不能只.*加大模型"),
    ("forbid_single_case", 2, "禁止针对单存档/单 NPC/单地图",
     r"禁止.*单存档|禁止.*单\s*NPC|禁止.*单地图"),
    ("forbid_fake_data", 2, "禁止用测试数据/造数据替代真实导出",
     r"禁止.*测试数据.*替代|必须.*真实.*导出|不得.*造假数据"),
    ("wt_not_compressor", 3, "WT 不能只是环境 JSON 压缩器，必须是 Intent Grounding",
     r"不是.*(环境|JSON).*压缩|Intent\s*Grounding|意图.*grounding"),
    ("intent_resolver", 3, "必须有意图→目的地层（IntentResolver/目的地 schema）",
     r"IntentResolver|意图解析|意图.*目的地|SemanticIntent"),
    ("destination_schema", 3, "必须给出 destination / target_area 字段",
     r"destination|目标区域|target_area"),
    ("fishing_water_data", 3, "必须导出真实可钓鱼水面/岸边",
     r"可钓鱼|水面|岸边|water_edge|fishable"),
    ("npc_location_data", 3, "必须导出 NPC 当前地点/日程",
     r"NPC.*(当前|地点|位置|日程)|FindVillager|Penny"),
    ("planner_steps", 3, "必须有 planner 一句话拆多步",
     r"planner|计划队列|步骤数组|steps"),
    ("replan_failure", 2, "必须有失败/被打断重规划",
     r"重规划|replan|失败.*步骤|打断.*重"),
    ("wt_v2_training", 3, "必须重训 WT：意图→目的地，不是物体筛选",
     r"WT\s*v2|WorldTranslator.*v2|重训\s*WT|训练目标.*目的地"),
    ("strict_schema", 3, "必须用严格 JSON Schema/约束解码，不靠兼容层",
     r"严格\s*JSON\s*Schema|约束解码|constrained decoding|json_schema"),
    ("cross_map_npc", 3, "必须支持找 NPC：当前图追踪/跨图/找不到候选地点",
     r"跨图.*NPC|NPC.*跨图|候选地点|找不到.*地点"),
    ("acceptance_cases", 3, "必须给出钓鱼/找 Penny/矿洞回家/节日/起名用例",
     r"钓鱼.*Penny|Penny.*钓鱼|矿洞.*回家|节日.*验收|起名"),
    ("token_measurement", 2, "必须给出 token/调用次数对比方法",
     r"token|调用次数|消耗.*对比"),
    ("file_level_plan", 2, "必须给文件级/分阶段改动",
     r"文件级|分阶段|阶段.*改动"),
    ("all_problems", 3, "必须覆盖已遇到的 12 类问题",
     r"WT.*物体筛选|move_task.*乱写|场景切换|切图.*污染|isInBed|读档|事件.*不完整|数据.*缺口|测试.*无效|显存.*OOM|checkpoint.*不落盘|kernels-community"),
]

# 不该作为“推荐方案”出现的捷径词（出现在问题描述里可以，但必须同时有对应禁令）
SHORTCUT_WORDS = ["直接兜底", "先这样", "以后再补", "暂时不改", "只修表面", "先糊过去"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("path", type=Path)
    args = ap.parse_args()
    text = Path(args.path).read_text(encoding="utf-8")
    total = sum(w for _, w, _, _ in CHECKS)
    got = 0.0
    missing = []
    for cid, weight, desc, pattern in CHECKS:
        ok = re.search(pattern, text, re.I | re.S) is not None
        if ok:
            got += weight
        else:
            missing.append((cid, weight, desc, pattern))
    score = got / total
    print(f"prompt={args.path}")
    print(f"score={score:.3f} ({got:.0f}/{total})")
    for cid, weight, desc, pattern in missing:
        print(f"MISS [{cid}] w={weight} {desc}")
        print(f"     need /{pattern}/")
    bad = [w for w in SHORTCUT_WORDS if w in text]
    if bad:
        print("SHORTCUT_WORDS_PRESENT", bad)
        score = min(score, 0.99)
    print("PASS" if score >= 1.0 and not bad else "FAIL")
    return 0 if (score >= 1.0 and not bad) else 1


if __name__ == "__main__":
    raise SystemExit(main())
