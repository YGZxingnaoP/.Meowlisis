#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WT v3 意图语料的“情境目录”：把星露谷真实玩法（节日/任务/献祭/传说鱼/矿层/作物）
映射到 12 个动作族，供强师生成语料时作为具体场景，避免只有空泛的“去砍树”。

数据来源：
- 本地 `game_mod/guide/*.md`、`datasets/real_world/game_data/Data__*.json`
- 中文 wiki（wiki.biligame.com/stardewvalley）节日/任务/献祭条目
- 不引入任何虚构设定；每条 scenario 只描述玩法事实，不规定坐标。

用法：
    from wt_scenario_catalog import build_scenarios
    scenarios = build_scenarios()   # [{family, situation, tags}]
"""
from __future__ import annotations

from typing import Dict, List

CROPS: Dict[str, List[str]] = {
    "spring": ["防风草", "土豆", "花椰菜", "青豆", "草莓", "甘蓝", "大蒜"],
    "summer": ["蓝莓", "甜瓜", "玉米", "辣椒", "西红柿", "小麦", "啤酒花", "向日葵"],
    "fall": ["南瓜", "蔓越莓", "茄子", "葡萄", "山药", "苋菜", "小麦"],
    "winter": ["冬季种子", "温室里的远古水果"],
}

FESTIVALS = [
    ("春季13日 复活节", "镇广场彩蛋狩猎，皮埃尔摊位卖草莓种子"),
    ("春季15-17日 沙漠节", "沙漠里的商店、竞速和挑战，时间照常流逝"),
    ("春季24日 花舞节", "森林里跳舞，邀请舞伴需要4心好感"),
    ("夏季11日 夏威夷宴会", "沙滩百乐汤，放什么材料会影响全村好感"),
    ("夏季20-21日 鳟鱼大赛", "煤矿森林河边钓虹鳟换黄金标签"),
    ("夏季28日 月光水母起舞", "晚上去沙滩看水母"),
    ("秋季16日 星露谷展览会", "镇上的农庄展览和星星币小游戏"),
    ("秋季27日 万灵节", "晚上镇上的迷宫，能拿黄金南瓜"),
    ("冬季8日 冰雪节", "森林冰钓比赛"),
    ("冬季12-13日 鱿鱼节", "全天钓鱿鱼换奖励"),
    ("冬季15-17日 夜市", "沙滩夜市和潜艇深海钓鱼"),
    ("冬季25日 冬日星盛宴", "神秘礼物交换，要提前准备礼物"),
]

QUESTS = [
    ("乔迪的请求", "给乔迪带一株新鲜花椰菜"),
    ("镇长的短裤", "找到刘易斯的紫色短裤，据说在玛妮房间"),
    ("黑莓篮子", "莱纳斯的篮子丢在隧道口附近"),
    ("潘姆渴了", "给潘姆一瓶淡啤酒，需要啤酒花和小桶"),
    ("讨牛欢心", "给玛妮一捆苋菜"),
    ("膝盖疗养", "给乔治一个辣椒"),
    ("雕刻南瓜", "给卡洛琳一个南瓜"),
    ("新鲜水果", "给艾米丽一个杏子"),
    ("水产调查", "给德米特里厄斯一条河豚"),
    ("士兵的星星", "给肯特一个杨桃"),
    ("征集：龙虾", "给格斯一只龙虾"),
    ("捕条鱿鱼", "给威利一条鱿鱼，冬天晚上海里能钓到"),
]

BUNDLES = [
    ("春季采集收集包", "野山葵、黄水仙、韭葱、蒲公英"),
    ("春季作物收集包", "防风草、青豆、花椰菜、土豆"),
    ("夏季作物收集包", "甜瓜、玉米、辣椒、西红柿"),
    ("秋季作物收集包", "南瓜、茄子、山药、蔓越莓"),
    ("锅炉房收集包", "铜锭、铁锭、金锭、石英、地晶、泪晶、火水晶"),
    ("鱼缸收集包", "各种季节鱼和蟹笼产物"),
    ("布告栏收集包", "各种料理和工匠物品"),
    ("保险柜收集包", "大量金币"),
]

LEGENDARY_FISH = ["传说之鱼", "绯红鱼", "安康鱼", "冰川鱼", "变异鲤鱼"]
SEASONAL_FISH = ["春季鲶鱼（雨天）", "夏季虹鳟", "秋季鲑鱼", "冬季鱿鱼", "夜市深海鱼"]
MINE_MILESTONES = ["5层", "10层", "20层", "40层", "60层", "80层", "100层", "120层", "骷髅矿洞", "火山地牢"]
TOOL_TIERS = ["铜制工具", "钢制工具", "金制工具", "铱制工具"]


def build_scenarios() -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []

    def add(family: str, situation: str, tag: str) -> None:
        out.append({"family": family, "situation": situation, "tag": tag})

    for season, crops in CROPS.items():
        for crop in crops:
            add("crop_work", f"{season}天，地里种着{crop}，要看成熟/浇水/补种", "作物")
            add("ship_items", f"收了一波{crop}，背包快满了想卖钱", "出货")
            add("clear_area", f"准备在{season}开新地种{crop}，先清理杂草树枝", "开地")

    for name, detail in FESTIVALS:
        add("npc_interact", f"{name}：{detail}，想找村民说话/邀请舞伴", "节日")
        add("explore", f"{name}：{detail}，想去现场逛逛看看", "节日")
        add("ship_items", f"{name}之前想把囤的作物卖掉换钱", "节日")
        add("crop_work", f"{name}前后要赶农活，怕耽误浇水收菜", "节日")

    for quest, detail in QUESTS:
        add("npc_interact", f"任务「{quest}」：{detail}", "任务")
        add("ship_items", f"任务「{quest}」需要的东西不够，想先卖点存货换钱买", "任务")

    for bundle, items in BUNDLES:
        add("store_items", f"社区中心{bundle}要{items}，想把材料分类存好", "献祭")
        add("mine_rock", f"社区中心{bundle}缺矿石类材料，下矿去挖", "献祭")
        add("fish", f"社区中心{bundle}缺鱼，去钓几条", "献祭")
        add("chop_tree", f"社区中心{bundle}缺木材/硬木，去砍树", "献祭")

    for fish in LEGENDARY_FISH:
        add("fish", f"想挑战传说鱼「{fish}」，查好季节天气去蹲点", "传说鱼")
    for fish in SEASONAL_FISH:
        add("fish", f"{fish}只有特定季节天气才好钓，今天正好", "鱼汛")

    for floor in MINE_MILESTONES:
        add("mine_rock", f"想下到{floor}挖矿，顺便敲石头找楼梯", "矿洞")
        add("home_and_escalate", f"在{floor}待太久，血量和体力都不够了，想赶紧回家", "矿洞")

    for tier in TOOL_TIERS:
        add("mine_rock", f"想升级到{tier}，需要攒矿石和钱", "升级")
        add("chop_tree", f"升级{tier}之前先囤木材和硬木", "升级")

    for npc in ["潘妮", "阿比盖尔", "莉亚", "玛鲁", "海莉", "艾米丽"]:
        add("npc_interact", f"想和{npc}提升好感，准备送ta喜欢的东西", "好感")
        add("npc_interact", f"听说{npc}今天在镇上，想去找ta聊两句", "日程")

    for animal in ["鸡", "牛", "羊", "猪", "兔子", "马"]:
        add("pet_animal", f"农场里的{animal}今天还没照料，想过去看看摸摸", "动物")
        add("store_items", f"{animal}产品收了一堆，想存进箱子", "动物")

    extra = [
        ("explore", "第一次去沙漠/矿洞/女巫小屋，想四处看看", "探索"),
        ("explore", "下雨天不出工，想在镇上随便走走", "探索"),
        ("home_and_escalate", "已经凌晨一点，再不走会晕倒，必须回家睡觉", "保命"),
        ("home_and_escalate", "体力只剩一点，今天想早点收工", "保命"),
        ("refill_can", "夏天作物多，水壶很快空了要去灌水", "浇水"),
        ("refill_can", "温室也要浇水，喷壶不够用", "浇水"),
        ("pet_animal", "猫今天还没摸，想先去看看它", "宠物"),
        ("clear_area", "春天农场杂草太多，想清出一片能走的路", "清理"),
        ("store_items", "背包里矿石化石和种子混在一起，想整理进箱子", "整理"),
        ("ship_items", "明天要买种子，今天先把矿石和鱼卖掉", "出货"),
        ("crop_work", "预报说明天绿雨，今天得把该浇的水浇完", "天气"),
        ("mine_rock", "想刷点煤炭烧锭，矿洞里石头多", "矿洞"),
        ("chop_tree", "想建鸡舍/谷仓，木材和硬木差很多", "建造"),
        ("fish", "想钓几条鱼做料理/完成任务", "料理"),
        ("npc_interact", "好久没见某个村民，想知道ta最近怎么样", "闲聊"),
        ("home_and_escalate", "今天干够了，想洗洗睡，明天早起", "休息"),
    ]
    for family, situation, tag in extra:
        add(family, situation, tag)

    for place in ["农场池塘", "河边", "海边", "水井", "温室水槽", "山顶湖"]:
        add("refill_can", f"水壶空了，去{place}灌满再回来浇地", "浇水")
        add("refill_can", f"浇到一半没水了，得去{place}补水", "浇水")
    for pet in ["猫", "狗", "马", "兔子"]:
        add("pet_animal", f"{pet}今天还没摸，想过去看看它", "宠物")
        add("pet_animal", f"外面下雨，想看看{pet}是不是在屋里", "宠物")
        add("pet_animal", f"想给{pet}刷刷毛/喂点东西再摸一摸", "宠物")
    for tree in ["橡树", "枫树", "松树", "桃花心木", "大树桩"]:
        add("chop_tree", f"想砍{tree}拿木材/硬木", "木材")
        add("chop_tree", f"农场里的{tree}挡路了，想砍掉", "木材")
    for place in ["镇上", "海边", "森林", "山上", "沙漠", "秘密森林", "矿洞入口"]:
        add("explore", f"想去{place}转一圈看看有什么", "探索")
    for time_text in ["天快黑了", "刚下矿回来", "干完农活", "过完节", "凌晨一点"]:
        add("home_and_escalate", f"{time_text}，想回家休息/睡觉", "作息")
    return out


if __name__ == "__main__":
    items = build_scenarios()
    print(len(items))
    for it in items[:10]:
        print(it)
