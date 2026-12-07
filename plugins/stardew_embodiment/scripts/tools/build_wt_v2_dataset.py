# -*- coding: utf-8 -*-
"""WorldTranslator v2 真实数据集构建器（6 大样本族 · 100+ 复杂场景 · 双留出）。

全部真值来自真实导出数据：
- datasets/real_world/maps/*.json            87 张真实地图（碰撞/物体/作物/建筑/warps）
- datasets/real_world/mines/level_*.json     150 层真实矿洞
- datasets/real_world/fishing_spots.json     游戏 BestCast 判定的真实可抛竿岸边
- datasets/real_world/npcs_and_pets.json     39 NPC + 宠物实时归属 + 当日真实日程
- datasets/real_world/world_graph.json       真实跨图边（warp + 门 + 营业时间）
- datasets/real_world/special_maps.json      节日 / 危险矿洞 / 当前矿层

标签生成：agent.world_translator_v2.resolve_reference（与运行时同一套确定性四态接地），
每条样本都过 validate_output 严格校验；标记 must_escalate 的负样本若真做得到会直接报错。

用法：
    python scripts/tools/build_wt_v2_dataset.py --total 24000
    python scripts/tools/build_wt_v2_dataset.py --total 600 --smoke
"""
from __future__ import annotations

import argparse
import json
import random
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from agent.schemas_v2 import MacroPlanStep, TargetHint  # noqa: E402
from agent.world_data import WorldData  # noqa: E402
from agent.world_translator_v2 import (  # noqa: E402
    GroundedWorldIndex,
    WorldTranslatorV2Service,
    resolve_reference,
    valid_maps_for_input,
    WT_V2_SYSTEM_PROMPT,
)

FAMILY_RATIOS: Dict[str, float] = {
    "cross_map_grounding": 0.25,
    "known_entity_tracking": 0.20,
    "unknown_location_search": 0.20,
    "local_primitive_and_sense": 0.15,
    "complex_ui_escalation": 0.10,
    "hard_negative_anti_halluc": 0.10,
}

VAL_MAP_FAMILY = {"Forest", "Woods", "Backwoods"}
TEST_MAP_FAMILY = {"Mine", "SkullCave", "Caldera", "Beach", "BeachNightMarket"}

FISHING_PHRASES = [
    "去河边或海边钓鱼 {n} 次", "去水边甩几杆钓会儿鱼", "今天去钓 {n} 条鱼回来",
    "找片开阔水域钓鱼", "背上鱼竿去岸边碰碰运气", "水边开阔的地方钓 {n} 次",
    "先把鱼竿拿出来去钓 {n} 杆", "去湖边钓鱼，钓够 {n} 次再回来",
]
MINE_PHRASES = [
    "去矿洞挖点矿石", "下矿打怪找矿石", "去矿洞下层探一探", "带上镐子去挖矿",
    "去矿洞刷点铜矿和煤", "下矿看看能挖到什么", "去矿洞再往下走几层",
]
SHOP_PHRASES = [
    "去商店买点种子", "去种子店看看有没有新种子", "去铁匠铺升级工具",
    "去餐吧买点吃的", "去杂货店补给一下", "去商店卖点东西换钱", "去牧场看看动物",
    "去鱼店买鱼饵", "去医院买点药", "去冒险家公会看看武器",
]
HARVEST_PHRASES = [
    "去把成熟的作物收掉", "农场该收菜了", "把能收的作物都收了",
    "去温室收一下作物", "检查一遍农场把熟了的摘了", "把熟透的果子收进背包",
]
WATER_PHRASES = [
    "去给作物浇水", "把还没浇的地浇一遍", "去农场浇水，别让作物旱着",
    "水壶灌满后给作物浇水", "去温室给作物浇水",
]
FORAGE_PHRASES = [
    "去附近摘点野果", "去林子里采集", "去海边捡点贝壳和海藻", "去山上找点采集物",
    "去野外看看有什么能摘的", "顺手把路上的采集物收了",
]
SHIP_PHRASES = [
    "把背包里用不上的东西放进出货箱", "去出货箱把今天的收成卖掉", "把矿石和鱼放进出货箱换钱",
]
SLEEP_PHRASES = [
    "回家睡觉", "天不早了去睡吧", "回农舍上床睡觉", "去床上休息到明天", "收工回家睡觉",
]
EXPLORE_PHRASES = [
    "去镇上逛逛", "去海边走走", "去森林转转", "随便去个没去过的地方看看", "去山上转转",
]
PET_PHRASES = [
    "去找到小猫并摸摸它", "找一下家里的猫，找到后摸摸头", "去撸一下猫",
    "帮我找下小猫顺便摸摸", "去看看宠物今天在哪儿，陪它玩会儿", "去找味噌摸摸它",
]
NPC_PHRASES = [
    "去找 {name} 聊聊天", "去跟 {name} 打个招呼", "找 {name} 说几句话",
    "去镇上找一下 {name}", "看看 {name} 现在在哪，过去找她", "去给 {name} 送个礼物",
]
MUSEUM_PHRASES = ["去博物馆捐点矿石", "去把矿物捐给博物馆", "去博物馆看看能不能捐赠"]
GUILD_PHRASES = ["去冒险家公会接任务", "去公会看看有什么委托", "去冒险家公会买把剑"]
SPA_PHRASES = ["去澡堂泡个澡回体力", "去温泉泡一会儿", "去澡堂放松一下"]
FESTIVAL_PHRASES = ["去参加今天的节日", "去节日现场看看", "今天是节日，去凑个热闹"]
UI_PHRASES: Dict[str, List[str]] = {
    "Dialogue": ["跟 {name} 聊聊，选第一个选项", "回答 {name} 的问题", "接着和 {name} 的对话往下选"],
    "ShopMenu": ["在商店里买 10 个防风草种子", "看看这家店有什么值得买的", "把背包里的东西卖一部分"],
    "NamingMenu": ["给新领养的宠物取个名字", "给小猫起个名字", "给宠物取名"],
    "FestivalQuestion": ["节日选项里选参加比赛", "节日里要不要报名", "节日活动选一个参加"],
    "LevelUpMenu": ["选择耕种职业", "升级后选矿工职业", "选一个职业技能"],
    "ShippingMenu": ["确认把东西卖掉", "结算今天的出货", "看看出货箱结算"],
    "CarpenterMenu": ["找木匠升级房子", "去木匠那里建个鸡舍", "找罗宾升级农舍"],
}
NEGATIVE_PHRASES: Dict[str, List[str]] = {
    "fish_no_rod": ["去钓鱼", "去水边甩两杆", "去钓几条鱼上来"],
    "shop_closed": ["去种子店买种子", "去杂货店补给", "去铁匠铺买矿石"],
    "no_money": ["去商店买点贵的种子", "去铁匠铺升级工具", "去鱼店买鱼饵"],
    "unknown_npc": ["去找张三聊天", "去跟不存在的人打个招呼", "去找一个叫小龙的村民"],
    "fake_map": ["去月球基地看看", "去龙宫泡澡", "去不存在的秘密基地"],
    "no_crop": ["去把成熟作物收了", "去温室收菜", "把农场的作物都收了"],
    "no_forage": ["去农场捡野果", "去矿洞里找采集物", "去商店捡贝壳"],
    "not_festival": ["去参加节日", "今天节日去凑热闹", "去节日现场看看"],
    "inventory_full": ["继续钓鱼", "再收一轮作物", "继续挖矿"],
    "night_fish": ["现在去钓鱼", "半夜去甩两杆", "深夜去钓鱼"],
}

LOCAL_TOOLS_BASE = ["斧头", "锄头", "喷壶（水 40/40）", "十字镐", "镰刀", "竹鱼竿", "生锈的剑"]

# 句式留出：val/test 只用这些"训练集从未出现"的说法，检验真实语义泛化
HOLDOUT_PHRASES: Dict[str, List[str]] = {
    "fish": ["去水边碰碰运气甩几杆", "带上竿去钓几条回来", "找个能抛竿的位置钓鱼"],
    "mine": ["下矿洞深处挖点矿", "往矿洞下层走，捡点矿石", "钻进矿洞挖一挖"],
    "shop": ["去店里看看有没有要补的", "进商店问问价", "去铺子转一圈"],
    "harvest": ["田里熟了的先摘下来", "收一收地里成熟的作物", "把该摘的都摘了"],
    "water": ["给地里缺水的那几株浇上", "把没浇过的地补上水", "去地里补水"],
    "forage": ["沿路看看能捡什么", "出门顺手采点东西", "去野地里寻摸采集物"],
    "ship": ["把东西丢进出货箱", "收成拿去换点钱", "把背包清一清卖掉"],
    "sleep": ["不早了，回屋躺下", "收摊回去睡", "困了，回家睡一觉"],
    "explore": ["随便走走看看附近", "出去转一圈", "去那边溜达溜达"],
    "pet": ["猫呢？找到就摸摸", "陪一下家里的毛孩子", "去把猫找着撸一会儿"],
    "npc_talk": ["去跟 {name} 说两句", "找 {name} 碰个面", "和 {name} 唠两句"],
    "npc_gift": ["把礼物带给 {name}", "给 {name} 送点东西", "去 {name} 那儿递个礼物"],
    "museum": ["把挖到的捐给博物馆", "去博物馆交件藏品", "走一趟博物馆"],
    "guild": ["去公会看看委托", "去冒险家协会问问", "去公会转一圈"],
    "spa": ["去泡个澡", "进澡堂歇一会儿", "去温泉松快松快"],
    "festival": ["今天有节日，去现场看看", "去赶今天的节日", "节日那边凑个热闹"],
    "ui": ["界面上的选项你挑一个继续", "把这个菜单处理掉", "按你的想法选一下"],
    "neg": ["照原计划做", "去试试看", "还是按刚才那个来"],
}


@dataclass
class Scenario:
    id: str
    family: str
    kind: str
    goal_type: str
    intent_key: str
    map: Optional[str] = None
    name: Optional[str] = None
    clock: Any = 700
    weather: str = "sun"
    tools: Optional[List[str]] = None
    extra: Dict[str, Any] = field(default_factory=dict)
    menu: Optional[str] = None
    phrases: Optional[List[str]] = None
    location_hint: str = "unknown"
    tags: List[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 场景目录：100+ 个真实锚定的复杂场景
# ---------------------------------------------------------------------------
def build_catalog(world: WorldData) -> List[Scenario]:
    sc: List[Scenario] = []
    maps = set(world.map_names())
    fish_maps = [m for m in world.fishing_maps() if world.fishing_spots(m)]
    npcs = [n for n in world.npcs if n.get("map")]
    rng_pick = random.Random(2026)
    rng_pick.shuffle(npcs)
    pet = world.pet()
    unreachable = _unreachable_maps(world)
    has_unreachable = bool(unreachable)

    def add(sid: str, family: str, kind: str, goal_type: str, intent_key: str, **kw: Any) -> None:
        sc.append(Scenario(id=sid, family=family, kind=kind, goal_type=goal_type, intent_key=intent_key, **kw))

    # ---- 1. 跨图地点/岸边/功能区接地（25%）----
    for i, m in enumerate(fish_maps[:8]):
        add(f"fish_{m.lower()}_am", "cross_map_grounding", "water_shore", "location_activity", "fish",
            clock=[620, 700, 800][i % 3])
        if i % 2 == 0:
            add(f"fish_{m.lower()}_eve", "cross_map_grounding", "water_shore", "location_activity", "fish",
                clock=[1700, 1800, 1900][i % 3])
    add("fish_rain", "cross_map_grounding", "water_shore", "location_activity", "fish", weather="rain", clock=800)
    add("fish_evening", "cross_map_grounding", "water_shore", "location_activity", "fish", clock=1850)
    add("fish_dawn", "cross_map_grounding", "water_shore", "location_activity", "fish", clock=610)

    for m in [x for x in ("Mountain", "Farm", "Town", "Beach") if x in maps]:
        add(f"mine_enter_{m.lower()}", "cross_map_grounding", "mine", "location_activity", "mine", map=m,
            clock=[700, 900, 1100, 1300][["Mountain", "Farm", "Town", "Beach"].index(m)])
    add("mine_descend_inside", "cross_map_grounding", "mine", "location_activity", "mine", map="Mine", clock=1000,
        extra={"in_mine": True, "mine_level": 5})
    add("mine_skull", "cross_map_grounding", "mine", "location_activity", "mine", map="Desert", clock=1300)
    add("mine_deep", "cross_map_grounding", "mine", "location_activity", "mine", map="Mine", clock=1500,
        extra={"in_mine": True, "mine_level": 40})

    for m in [x for x in ("SeedShop", "Blacksmith", "Saloon", "JojaMart", "AnimalShop", "FishShop", "Hospital") if x in maps]:
        add(f"shop_{m.lower()}", "cross_map_grounding", "shop", "location_activity", "shop", map="Town",
            clock=[1000, 1100, 1200, 1400, 1500, 1600, 1700][[x for x in ("SeedShop", "Blacksmith", "Saloon", "JojaMart", "AnimalShop", "FishShop", "Hospital") if x in maps].index(m)])
    if "AdventureGuild" in maps:
        add("visit_adventureguild", "cross_map_grounding", "shop", "location_activity", "guild", map="Town", clock=1200)
    if "ArchaeologyHouse" in maps:
        add("visit_museum", "cross_map_grounding", "shop", "location_activity", "museum", map="Town", clock=1200)
    if "BathHouse_Pool" in maps:
        add("spa_relax", "cross_map_grounding", "shop", "location_activity", "spa", map="Town", clock=1500)

    for sid, m, clock in (("harvest_farm", "Farm", 900), ("harvest_farm_eve", "Farm", 1750),
                          ("harvest_greenhouse", "Greenhouse", 1100)):
        if m in maps:
            add(sid, "cross_map_grounding", "crop", "location_activity", "harvest", map=m, clock=clock)
    add("water_farm", "cross_map_grounding", "crop", "location_activity", "water", map="Farm", clock=700)
    add("water_farm_noon", "cross_map_grounding", "crop", "location_activity", "water", map="Farm", clock=1250)
    add("ship_items", "cross_map_grounding", "crop", "location_activity", "ship", map="Farm", clock=1700)
    add("ship_items_late", "cross_map_grounding", "crop", "location_activity", "ship", map="Farm", clock=2000)
    for sid, m, clock in (("forage_forest", "Forest", 800), ("forage_woods", "Woods", 1000),
                          ("forage_beach", "Beach", 1200), ("forage_mountain", "Mountain", 1500),
                          ("forage_backwoods", "Backwoods", 1700)):
        if m in maps:
            add(sid, "cross_map_grounding", "forage", "area_exploration", "forage", map=m, clock=clock)
    add("explore_town", "cross_map_grounding", "exploration", "area_exploration", "explore", map="Farm", clock=1000)
    add("explore_beach", "cross_map_grounding", "exploration", "area_exploration", "explore", map="Town", clock=1400)
    add("explore_forest", "cross_map_grounding", "exploration", "area_exploration", "explore", map="Town", clock=900)
    add("sleep_from_town", "cross_map_grounding", "home", "return_and_rest", "sleep", map="Town", clock=2200)
    add("sleep_from_farm", "cross_map_grounding", "home", "return_and_rest", "sleep", map="Farm", clock=2350)
    add("sleep_from_beach", "cross_map_grounding", "home", "return_and_rest", "sleep", map="Beach", clock=2300)
    add("sleep_from_mine", "cross_map_grounding", "home", "return_and_rest", "sleep", map="Mine", clock=2330,
        extra={"in_mine": True, "mine_level": 12})
    add("festival_day", "cross_map_grounding", "festival", "location_activity", "festival", clock=900,
        extra={"is_festival": True})
    add("festival_noon", "cross_map_grounding", "festival", "location_activity", "festival", clock=1200,
        extra={"is_festival": True})

    # ---- 2. 去向明确实体追踪（20%）----
    for i, n in enumerate(npcs[:12]):
        live = str(n.get("map"))
        add(f"npc_local_{str(n.get('name')).lower()}", "known_entity_tracking", "npc", "entity_interaction",
            "npc_talk", map=live, name=str(n.get("name")), clock=[900, 1200, 1600][i % 3],
            tags=[f"npc:{n.get('name')}"])
        alt = _pick_reachable_not(world, live, rng_pick)
        if alt:
            add(f"npc_cross_{str(n.get('name')).lower()}", "known_entity_tracking", "npc", "entity_interaction",
                "npc_talk", map=alt, name=str(n.get("name")), clock=[900, 1200, 1600][(i + 1) % 3],
                tags=[f"npc:{n.get('name')}"])
    if pet:
        pet_map = str(pet.get("map") or "FarmHouse")
        add("pet_local", "known_entity_tracking", "pet", "entity_interaction", "pet", map=pet_map, clock=800)
        alt = _pick_reachable_not(world, pet_map, rng_pick)
        if alt:
            add("pet_cross", "known_entity_tracking", "pet", "entity_interaction", "pet", map=alt, clock=1000)
        add("pet_rain", "known_entity_tracking", "pet", "entity_interaction", "pet", map="Farm", weather="rain", clock=1100)
        add("pet_evening", "known_entity_tracking", "pet", "entity_interaction", "pet", map="Farm", clock=2000)
        add("pet_morning", "known_entity_tracking", "pet", "entity_interaction", "pet", map="FarmHouse", clock=620)
    for i, n in enumerate(npcs[12:20]):
        add(f"npc_gift_{str(n.get('name')).lower()}", "known_entity_tracking", "npc", "entity_interaction",
            "npc_gift", map=str(n.get("map")), name=str(n.get("name")), clock=1300,
            tags=[f"npc:{n.get('name')}"])

    # ---- 3. 去向不明搜索与候选回退（20%）----
    for i, n in enumerate(npcs[:6]):
        cur = unreachable[i % len(unreachable)] if has_unreachable else "IslandSouth"
        add(f"search_npc_{str(n.get('name')).lower()}", "unknown_location_search", "npc", "entity_interaction",
            "npc_talk", map=cur, name=str(n.get("name")), clock=[900, 1300, 1800][i % 3],
            tags=[f"npc:{n.get('name')}"])
    if pet and has_unreachable:
        add("search_pet_unknown", "unknown_location_search", "pet", "entity_interaction", "pet",
            map=unreachable[0], clock=1000)
        add("search_pet_rain", "unknown_location_search", "pet", "entity_interaction", "pet",
            map=unreachable[0], weather="rain", clock=1500)
    for i, m in enumerate(_maps_without_forage(world)[:10]):
        add(f"search_forage_{m.lower()}", "unknown_location_search", "forage", "area_exploration", "forage",
            map=m, clock=[800, 1100, 1400, 1700][i % 4])
    add("search_mine_unknown", "unknown_location_search", "mine", "location_activity", "mine", map="Beach", clock=1200)
    add("search_shop_unknown", "unknown_location_search", "shop", "location_activity", "shop", map="Forest", clock=1100)
    add("search_home_unknown", "unknown_location_search", "home", "return_and_rest", "sleep", map="Forest", clock=2300)

    # ---- 4. 简单原语编排与环境感知压缩（15%）----
    add("sense_low_energy", "local_primitive_and_sense", "water_shore", "location_activity", "fish",
        map="Farm", clock=1900, extra={"energy": 15}, tags=["low_energy"])
    add("sense_night_fish", "local_primitive_and_sense", "water_shore", "location_activity", "fish",
        map="Farm", clock=2200, tags=["night"])
    add("sense_rain_harvest", "local_primitive_and_sense", "crop", "location_activity", "harvest",
        map="Farm", clock=900, weather="rain")
    add("sense_dead_crops", "local_primitive_and_sense", "crop", "location_activity", "harvest",
        map="Farm", clock=1000)
    add("sense_inventory_full", "local_primitive_and_sense", "crop", "location_activity", "harvest",
        map="Farm", clock=1050, extra={"free_slots": 0})
    add("sense_mine_low_hp", "local_primitive_and_sense", "mine", "location_activity", "mine",
        map="Mine", clock=1600, extra={"in_mine": True, "mine_level": 20, "health": 18})
    add("sense_evening_ship", "local_primitive_and_sense", "crop", "location_activity", "ship",
        map="Farm", clock=2050)
    add("sense_pet_then_sleep", "local_primitive_and_sense", "pet", "entity_interaction", "pet",
        map="FarmHouse", clock=2100)
    add("sense_water_before_sunrise", "local_primitive_and_sense", "crop", "location_activity", "water",
        map="Farm", clock=610)
    add("sense_forage_evening", "local_primitive_and_sense", "forage", "area_exploration", "forage",
        map="Forest", clock=1930)
    add("sense_sleep_urgent", "local_primitive_and_sense", "home", "return_and_rest", "sleep",
        map="Town", clock=2450, extra={"energy": 12})
    add("sense_mine_exit", "local_primitive_and_sense", "home", "return_and_rest", "sleep",
        map="Mine", clock=2400, extra={"in_mine": True, "mine_level": 35, "health": 25})
    add("sense_shop_evening", "local_primitive_and_sense", "shop", "location_activity", "shop",
        map="Town", clock=2000, tags=["late_shop"])
    add("sense_spa_low_energy", "local_primitive_and_sense", "shop", "location_activity", "spa",
        map="Town", clock=1700, extra={"energy": 25})
    add("sense_harvest_rain", "local_primitive_and_sense", "crop", "location_activity", "harvest",
        map="Farm", clock=1500, weather="rain")

    # ---- 5. 复杂交互升级（10%）----
    for menu, phrases in UI_PHRASES.items():
        left = "Dialogue" if menu in ("Dialogue", "NamingMenu") else "LevelUpMenu"
        add(f"ui_{menu.lower()}", "complex_ui_escalation",
            "npc" if left == "Dialogue" else "shop", "entity_interaction", "ui",
            map="Town", clock=1200, menu=menu, phrases=phrases,
            name="Penny" if menu in ("Dialogue", "NamingMenu") else None,
            tags=["must_escalate"])

    # ---- 6. 困难负样本与抗幻觉（10%）----
    crop_maps = {m for m in world.map_names() if any(c["ready"] for c in world.crops(m))}
    forage_maps = {m for m in world.map_names() if world.forage(m)}
    far_from_crop = _maps_far_from(world, crop_maps)
    far_from_forage = _maps_far_from(world, forage_maps)
    add("neg_fish_no_rod", "hard_negative_anti_halluc", "water_shore", "location_activity", "neg",
        map="Farm", clock=900, tools=["斧头", "十字镐"], extra={"has_rod": False},
        phrases=NEGATIVE_PHRASES["fish_no_rod"], tags=["must_escalate"])
    add("neg_shop_closed", "hard_negative_anti_halluc", "shop", "location_activity", "neg",
        map="Town", clock=2230, phrases=NEGATIVE_PHRASES["shop_closed"], tags=["must_escalate"])
    add("neg_shop_early", "hard_negative_anti_halluc", "shop", "location_activity", "neg",
        map="Town", clock=700, phrases=NEGATIVE_PHRASES["shop_closed"], tags=["must_escalate"])
    add("neg_no_money", "hard_negative_anti_halluc", "shop", "location_activity", "neg",
        map="Town", clock=1200, extra={"money": 0}, phrases=NEGATIVE_PHRASES["no_money"], tags=["must_escalate"])
    add("neg_unknown_npc", "hard_negative_anti_halluc", "npc", "entity_interaction", "neg",
        map="Town", name="张三", clock=1200, phrases=NEGATIVE_PHRASES["unknown_npc"], tags=["must_escalate"])
    add("neg_fake_map", "hard_negative_anti_halluc", "exploration", "area_exploration", "neg",
        map="Farm", clock=1000, location_hint="LunarBase", phrases=NEGATIVE_PHRASES["fake_map"],
        tags=["must_escalate"])
    add("neg_fake_hint", "hard_negative_anti_halluc", "pet", "entity_interaction", "neg",
        map="FarmHouse", clock=900, location_hint="LunarBase", phrases=PET_PHRASES[:2], tags=["must_escalate"])
    add("neg_no_crop", "hard_negative_anti_halluc", "crop", "location_activity", "neg",
        map=(far_from_crop[0] if far_from_crop else "IslandSouth"), clock=1000,
        phrases=NEGATIVE_PHRASES["no_crop"], tags=["must_escalate"])
    add("neg_no_forage", "hard_negative_anti_halluc", "forage", "area_exploration", "neg",
        map=(far_from_forage[0] if far_from_forage else "IslandSouth"), clock=1000,
        phrases=NEGATIVE_PHRASES["no_forage"], tags=["must_escalate"])
    add("neg_not_festival", "hard_negative_anti_halluc", "festival", "location_activity", "neg",
        map="Town", clock=1200, phrases=NEGATIVE_PHRASES["not_festival"], tags=["must_escalate"])
    add("neg_night_fish", "hard_negative_anti_halluc", "water_shore", "location_activity", "neg",
        map="Farm", clock=2500, phrases=NEGATIVE_PHRASES["night_fish"], tags=["must_escalate"])
    add("neg_inventory_full", "hard_negative_anti_halluc", "crop", "location_activity", "neg",
        map="Farm", clock=1000, extra={"free_slots": 0}, phrases=NEGATIVE_PHRASES["inventory_full"],
        tags=["must_escalate"])
    add("neg_inventory_full_fish", "hard_negative_anti_halluc", "water_shore", "location_activity", "neg",
        map="Farm", clock=900, extra={"free_slots": 0}, phrases=NEGATIVE_PHRASES["inventory_full"],
        tags=["must_escalate"])
    add("neg_dead_hp_mine", "hard_negative_anti_halluc", "mine", "location_activity", "neg",
        map="Mine", clock=1600, extra={"in_mine": True, "mine_level": 30, "health": 8},
        phrases=["继续下矿打怪", "再往矿洞深处走", "把这个矿洞刷完"],
        tags=["must_escalate"])

    return [s for s in sc if s.map is None or s.map in maps or s.map.startswith("MineShaft")]


def _pick_reachable_not(world: WorldData, src: str, rng: random.Random) -> Optional[str]:
    reach = world.reachable_maps(src, 4)
    cands = [m for m, h in reach.items() if 0 < h <= 4 and m != src]
    return rng.choice(cands) if cands else None


def _maps_without_forage(world: WorldData) -> List[str]:
    """真实地图里没有可采集物、但 4 跳内能到有采集物地点的当前地图（构造"去哪摘野果"的搜索样本）。"""
    forage_maps = {m for m in world.map_names() if world.forage(m)}
    out: List[str] = []
    for m in world.map_names():
        if m in forage_maps or m.startswith("level_") or not world.map_payload(m):
            continue
        reach = world.reachable_maps(m, 4)
        if any(fm in reach for fm in forage_maps):
            out.append(m)
    return out


def _maps_far_from(world: WorldData, targets: set, hops: int = 4) -> List[str]:
    """4 跳内到不了任何 targets 的当前地图（构造"真的做不到"的负样本）。"""
    out: List[str] = []
    for m in world.map_names():
        if m.startswith("level_") or not world.map_payload(m):
            continue
        reach = set(world.reachable_maps(m, hops))
        if not (reach & targets):
            out.append(m)
    return out


def _unreachable_maps(world: WorldData) -> List[str]:
    """从 FarmHouse 出发不可达的地图（例如需要坐船的岛），用来构造"去向不明"样本。"""
    reach = world.reachable_maps("FarmHouse", 6)
    out = [m for m in world.map_names() if m not in reach and world.map_payload(m) and not m.startswith("level_")]
    out.sort()
    return out


# ---------------------------------------------------------------------------
# 采样
# ---------------------------------------------------------------------------
def phrase_set(split: str, key: str, scenario: Scenario) -> List[str]:
    table = {
        "fish": FISHING_PHRASES, "mine": MINE_PHRASES, "shop": SHOP_PHRASES,
        "harvest": HARVEST_PHRASES, "water": WATER_PHRASES, "forage": FORAGE_PHRASES,
        "ship": SHIP_PHRASES, "sleep": SLEEP_PHRASES, "explore": EXPLORE_PHRASES,
        "pet": PET_PHRASES, "npc_talk": NPC_PHRASES, "npc_gift": NPC_PHRASES,
        "museum": MUSEUM_PHRASES, "guild": GUILD_PHRASES, "spa": SPA_PHRASES,
        "festival": FESTIVAL_PHRASES,
    }
    if split != "train" and key in HOLDOUT_PHRASES:
        base = HOLDOUT_PHRASES[key]
    else:
        base = scenario.phrases or table.get(key) or ["去做点事"]
    out: List[str] = []
    for p in base:
        if "{name}" in p:
            if scenario.name:
                out.append(p.format(name=scenario.name))
            continue
        out.append(p.replace("{n}", str([3, 5, 8][len(out) % 3])).replace("{map}", scenario.map or "水边"))
    return out or ["去做点事"]


def _player_pos(world: WorldData, map_name: str, rng: random.Random) -> Tuple[int, int]:
    loc = world.map_payload(map_name) or {}
    w = int(loc.get("width") or 0)
    h = int(loc.get("height") or 0)
    passability = loc.get("passability") or []
    cells: List[Tuple[int, int]] = []
    for y in range(min(h, len(passability))):
        row = passability[y] or []
        for x in range(min(w, len(row))):
            info = row[x] or {}
            if info.get("passable") and not info.get("touch_warp"):
                cells.append((x, y))
    if not cells:
        return (max(1, w // 2), max(1, h // 2))
    mid = sorted(cells, key=lambda c: abs(c[0] - w / 2) + abs(c[1] - h / 2))[: max(1, len(cells) // 2)]
    return rng.choice(mid or cells)


def _local_objects(world: WorldData, map_name: str, pos: Tuple[int, int], limit: int = 10) -> List[Dict[str, Any]]:
    loc = world.map_payload(map_name) or {}
    items: List[Tuple[int, Dict[str, Any]]] = []
    for o in loc.get("objects") or []:
        x, y = int(o.get("x") or 0), int(o.get("y") or 0)
        items.append((abs(x - pos[0]) + abs(y - pos[1]), {
            "id": f"{str(o.get('name'))}:{x}:{y}",
            "type": str(o.get("type") or "object"),
            "name": str(o.get("name") or ""),
            "position": [x, y],
        }))
    for tf in loc.get("terrain_features") or []:
        kind = str(tf.get("type") or "")
        if kind in ("Tree", "HoeDirt", "Grass", "Bush"):
            x, y = int(tf.get("x") or 0), int(tf.get("y") or 0)
            name = "Tree" if kind == "Tree" else ("Crop" if tf.get("crop") else kind)
            items.append((abs(x - pos[0]) + abs(y - pos[1]), {
                "id": f"{name}:{x}:{y}", "type": kind.lower(), "name": name, "position": [x, y],
            }))
    items.sort(key=lambda it: it[0])
    return [it[1] for it in items[:limit]]


def _local_entities(world: WorldData, map_name: str, limit: int = 8) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for n in world.npcs_on_map(map_name):
        pos = n.get("position") or [0, 0]
        out.append({"id": f"npc:{n.get('name')}", "kind": "npc", "name": n.get("name"),
                    "position": [int(pos[0]), int(pos[1])]})
    for p in world.pets_on_map(map_name):
        pos = p.get("position") or [0, 0]
        out.append({"id": f"pet:{p.get('name')}", "kind": "pet", "name": p.get("name"),
                    "position": [int(pos[0]), int(pos[1])]})
    return out[:limit]


def build_sample(world: WorldData, index: GroundedWorldIndex, service: WorldTranslatorV2Service,
                 scenario: Scenario, split: str, rng: random.Random) -> Dict[str, Any]:
    cur = scenario.map or rng.choice(["Farm", "Town", "Forest", "Mountain", "Beach"])
    pos = _player_pos(world, cur, rng)
    tools = list(scenario.tools) if scenario.tools is not None else list(LOCAL_TOOLS_BASE)
    extra: Dict[str, Any] = {
        "has_rod": any("鱼竿" in t for t in tools),
        "money": 950,
        "energy": 220,
        "max_energy": 270,
        "health": 100,
        "max_health": 100,
        "is_festival": False,
        "in_mine": cur in ("Mine", "SkullCave", "Caldera"),
    }
    extra.update(scenario.extra or {})

    step = MacroPlanStep(
        step_id=str(scenario.id),
        intent_text=rng.choice(phrase_set(split, scenario.intent_key, scenario)),
        goal_type=scenario.goal_type,
        target_hint=TargetHint(kind=scenario.kind, name=scenario.name, location_hint=scenario.location_hint),
    )
    if scenario.menu:
        extra["menu"] = scenario.menu
    wt_input = service.build_input(
        step, cur, pos, scenario.weather, scenario.clock, tools,
        _local_objects(world, cur, pos), _local_entities(world, cur), extra,
    )
    if scenario.menu:
        wt_input["ui_state"] = {"type": scenario.menu}
    out = resolve_reference(wt_input)
    report = service.validate_output(wt_input, out)
    if not report.valid:
        raise RuntimeError(f"样本未通过严格校验 scenario={scenario.id} map={cur}: {report.errors}")
    if "must_escalate" in scenario.tags and not out.needs_escalation.get("required"):
        raise RuntimeError(
            f"负样本没有真正升级 scenario={scenario.id} map={cur} mode={out.destination_resolution_mode} "
            f"dest={out.destination.map_name}；真实索引里其实做得到，必须换成真正不可行的前提"
        )

    dest_map = out.destination.map_name
    known_maps = sorted(valid_maps_for_input(wt_input))
    dest_family = "val" if dest_map in VAL_MAP_FAMILY else ("test" if dest_map in TEST_MAP_FAMILY else "train")
    cur_family = "val" if cur in VAL_MAP_FAMILY else ("test" if cur in TEST_MAP_FAMILY else "train")
    map_family = "val" if "val" in (dest_family, cur_family) else ("test" if "test" in (dest_family, cur_family) else "train")
    return {
        "id": f"{split}-{scenario.id}-{rng.randrange(1 << 30):08x}",
        "family": scenario.family,
        "scenario_id": scenario.id,
        "split": split,
        "messages": [
            {"role": "system", "content": WT_V2_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(wt_input, ensure_ascii=False, separators=(",", ":"))},
            {"role": "assistant", "content": json.dumps(out.to_dict(), ensure_ascii=False, separators=(",", ":"))},
        ],
        "expected": {
            "destination_map": dest_map,
            "resolution_mode": out.destination_resolution_mode,
            "primitive": out.arrival_action.primitive_cmd,
            "escalate": bool(out.needs_escalation.get("required")),
        },
        "meta": {
            "scenario_id": scenario.id,
            "tags": list(scenario.tags),
            "known_maps": known_maps,
            "local_object_ids": [o["id"] for o in wt_input["local_snapshot"]["objects"]],
            "local_entity_ids": [e["id"] for e in wt_input["local_snapshot"]["dynamic_entities"]],
            "current_map": cur,
            "destination_map": dest_map,
            "phrase_holdout": split != "train",
            "map_family": map_family,
        },
    }


# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="构建 WorldTranslator v2 真实数据集")
    parser.add_argument("--data-dir", type=Path, default=PLUGIN_ROOT / "datasets" / "real_world")
    parser.add_argument("--out-dir", type=Path, default=PLUGIN_ROOT / "datasets" / "wt_v2_sft")
    parser.add_argument("--total", type=int, default=24000)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--smoke", action="store_true", help="小样本冒烟（不做规模校验）")
    args = parser.parse_args()

    rng = random.Random(args.seed)
    world = WorldData(data_dir=args.data_dir).load()
    index = GroundedWorldIndex(world)
    service = WorldTranslatorV2Service(index)
    catalog = build_catalog(world)
    if not catalog:
        raise RuntimeError("场景目录为空：真实数据没有加载？")
    by_family: Dict[str, List[Scenario]] = {}
    for s in catalog:
        by_family.setdefault(s.family, []).append(s)
    for fam in FAMILY_RATIOS:
        if fam not in by_family:
            raise RuntimeError(f"缺少样本族 {fam} 的场景")
    print(f"[catalog] scenarios={len(catalog)} families=" + ", ".join(f"{k}:{len(v)}" for k, v in by_family.items()))

    total = max(30, args.total)
    train_n = int(total * 0.8)
    val_n = int(total * 0.1)
    splits = {"train": train_n, "val": val_n, "test": total - train_n - val_n}
    if args.smoke:
        splits = {"train": 12, "val": 6, "test": 6}

    args.out_dir.mkdir(parents=True, exist_ok=True)
    families = list(FAMILY_RATIOS.keys())
    weights = [FAMILY_RATIOS[f] for f in families]
    stats: Dict[str, Dict[str, int]] = {}
    produced: Dict[str, List[Dict[str, Any]]] = {k: [] for k in splits}

    # 预探测每个场景落在哪个地图家族：按 split 只从对应池子抽，避免 8% 的低接受率
    probe_rng = random.Random(args.seed + 1)
    pools: Dict[str, Dict[str, List[Scenario]]] = {"train": {}, "val": {}, "test": {}}
    for s in catalog:
        try:
            rec = build_sample(world, index, service, s, "train", probe_rng)
        except Exception:  # noqa: BLE001
            continue
        fam_key = rec["meta"]["map_family"]
        pools[fam_key].setdefault(s.family, []).append(s)
    for k in pools:
        if not pools[k]:
            pools[k] = {f: [x for x in catalog if x.family == f] for f in families}
    print(
        "[pools] " + " | ".join(f"{k}:" + ",".join(f"{f}={len(v)}" for f, v in pools[k].items()) for k in pools),
        flush=True,
    )

    for split, quota in splits.items():
        attempts = 0
        last_log = 0
        max_attempts = quota * 10 + 2000
        bucket = pools.get(split) or {}
        avail_fams = [f for f in families if bucket.get(f)]
        avail_weights = [FAMILY_RATIOS[f] for f in avail_fams]
        while len(produced[split]) < quota and attempts < max_attempts:
            attempts += 1
            fam = rng.choices(avail_fams, weights=avail_weights, k=1)[0]
            scenario = rng.choice(bucket[fam])
            rec = build_sample(world, index, service, scenario, split, rng)
            fam_of_map = rec["meta"]["map_family"]
            # 严格地图家族隔离：train 绝不含 Forest/Woods/Backwoods 与 Mine/Beach/Caldera 家族
            if fam_of_map != split:
                continue
            produced[split].append(rec)
            stats.setdefault(split, {})
            stats[split][rec["family"]] = stats[split].get(rec["family"], 0) + 1
            if len(produced[split]) - last_log >= 500:
                last_log = len(produced[split])
                print(f"[{split}] {last_log}/{quota}（尝试 {attempts} 次）", flush=True)
        if len(produced[split]) < quota:
            print(f"[warn] split={split} 只产出 {len(produced[split])}/{quota}（尝试 {attempts} 次，真实数据可组合空间不足）", flush=True)

    for split, records in produced.items():
        path = args.out_dir / f"{split}.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print(f"[write] {path} {len(records)} 条")

    manifest = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "data_dir": str(args.data_dir),
        "total": sum(len(v) for v in produced.values()),
        "splits": {k: len(v) for k, v in produced.items()},
        "family_ratio_target": FAMILY_RATIOS,
        "family_counts": stats,
        "catalog_scenarios": len(catalog),
        "catalog_by_family": {k: len(v) for k, v in by_family.items()},
        "holdout": {"val_map_family": sorted(VAL_MAP_FAMILY), "test_map_family": sorted(TEST_MAP_FAMILY)},
        "real_sources": {
            "maps": len(world.locations),
            "mines": len([m for m in world.map_names() if str(m).startswith("level_")]),
            "fishing_maps": len(world.fishing),
            "npcs": len(world.npcs),
            "pets": len(world.pets),
            "graph_edges": len(world.graph_edges),
        },
    }
    (args.out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
