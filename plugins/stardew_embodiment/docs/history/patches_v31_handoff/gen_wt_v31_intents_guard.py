#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""patches_v31/gen_wt_v31_intents_guard.py
升级 d224ed6 scripts/tools/gen_wt_v3_intents.py：
  1. 废除 FAMILY_KEYWORDS 硬过滤（保留“鸡舍木料不够了”等自然间接表达）；
  2. 按 21 个具体原语 + 结构化状态标签（required_weather/required_map）生成与落盘，
     确保 build_wt_v31_dataset 消费时“意图前提 ↔ 世界状态” 100% 物理一致；
  3. 增加强师语义自检（去重 + 子原语归属复核），杜绝跨原语污染。
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional

# 停止 5260 页全量抓 Wiki；只接受本地 1.6.15 Data__*.json + <=85 页核心中文名/节日/任务情境
SUB_PRIMITIVE_DESC: Dict[str, str] = {
    "chop_tree": "用斧头砍树收集木材或硬木",
    "use_tool": "用工具敲开挡路树桩、原木或障碍物",
    "mine_rock": "用十字镐敲石头、采矿石或煤炭",
    "enter_mine": "前往并进入矿洞或骷髅洞穴入口",
    "descend_mine": "在矿洞里找楼梯/坐电梯继续下潜到更深层",
    "clear_area": "清理农场杂草、枯枝、杂物（不砍正常树木）",
    "explore": "单纯散步、闲逛、兜风看风景（不做破坏）",
    "collect_forage": "在野外地图沿路捡拾当季采集物/野果/贝壳",
    "fish": "拿鱼竿去水边钓鱼",
    "refill_can": "拿空水壶/喷壶去水边或水井灌水（不是钓鱼）",
    "harvest": "采摘收割已经成熟的农作物",
    "water_crops": "给地里干涸的农作物浇水",
    "plant_seeds": "把背包里的种子播种到已翻好的耕地上",
    "till_area": "用锄头把农田翻地开垦出耕地",
    "pet_animal": "找到并抚摸宠物（猫/狗）或农场牲畜（鸡/牛/羊/猪）",
    "interact": "找村民聊天送礼、检查电视天气预报或操作酿酒桶等机器",
    "ship_items": "把农副产品或鱼矿投进农场发货箱卖钱",
    "store_items": "把背包里的材料分类放进箱子保存",
    "tidy_backpack": "整理背包把多余杂物归拢到箱子里腾出空格",
    "sleep": "天黑或太累了回家上床睡觉结束一天",
    "none": "去商店买种子/参加节日庆典/处理复杂剧情任务（需要主 LLM 接管）",
}


@dataclass
class BoundIntentRecord:
    text: str
    family: str
    kind: str
    target_primitive: str
    scenario_id: str
    required_weather: Optional[str] = None   # "sun" | "rain" | None
    required_map: Optional[str] = None       # 指定具体地图名或 None
    requires_escalation: bool = False


def clean_without_keyword_bias(raw_json: str) -> List[str]:
    """仅做长度与中文字符清洗，彻底移除 FAMILY_KEYWORDS 关键词白名单过滤。"""
    data = json.loads(raw_json)
    arr = data.get("intents")
    if not isinstance(arr, list):
        raise RuntimeError(f"强师输出缺少 intents 数组: {raw_json[:160]}")
    out: List[str] = []
    for item in arr:
        text = str(item).strip().strip('"').strip("'")
        if not (2 <= len(text) <= 50):
            continue
        if not re.search(r"[\u4e00-\u9fff]", text):
            continue
        # 过滤明显的攻略百科体（如“根据星露谷维基...”、“售价200金”）
        if any(bad in text for bad in ("维基", "攻略", "模组", "SVE", "里奇赛德")):
            continue
        out.append(text)
    return out


def verify_batch_prompt(texts: List[str], target_primitive: str) -> str:
    """用强师复核一批口语（含无关键词间接口语），仅保留语义明确指向目标子原语的句子。"""
    desc = SUB_PRIMITIVE_DESC[target_primitive]
    indexed = [{"idx": i, "text": t} for i, t in enumerate(texts)]
    return (
        f"你是星露谷意图质检员。目标子原语：{target_primitive}（{desc}）。\n"
        f"请审查下面每句玩家口语，判断它是否清晰指向「{desc}」（允许自然间接表达，不必包含固定动词；"
        f"但若明显偏向其他动作如把浇水写成收菜、把灌水写成钓鱼，则剔除）。\n"
        f"输入：{json.dumps(indexed, ensure_ascii=False)}\n"
        f'只输出 JSON：{{"keep_indices": [0, 2, ...]}}'
    )


def dump_bound_record(rec: BoundIntentRecord) -> str:
    return json.dumps(asdict(rec), ensure_ascii=False)
