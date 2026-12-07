# -*- coding: utf-8 -*-
"""冻结交互注册表：57 工具 + 136 Action 前缀 + 123 Data 表。

输出 docs/interaction_registry.json 与 docs/INTERACTION_COVERAGE.md。
每个条目必须有 status/handler；禁止静默遗漏。
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from agent.execution.action_router import classify_action  # noqa: E402
from agent.execution.exec_types import PRIMITIVE_TO_TOOL  # noqa: E402

INV = ROOT / "docs" / "interactions_inventory.json"
OUT_JSON = ROOT / "docs" / "interaction_registry.json"
OUT_MD = ROOT / "docs" / "INTERACTION_COVERAGE.md"

# 由 Python 执行层直接映射的 primitive（以代码为准，不手写）
EXECUTOR_TOOLS = set(PRIMITIVE_TO_TOOL)
MOTION_TOOLS = {"move_to", "travel_to", "walk_path", "cross_warp"}
UI_CONTROL_TOOLS = {
    "menu_click", "close_menu", "force_clear_ui", "skip_event", "leave_festival",
    "set_name", "wait", "choose_profession",
}
MULTIPLAYER_TOOLS = {"say", "set_mode", "wait_chat", "follow", "propose"}
TASK_TOOLS = {
    "explore_mine", "leave_mine", "till_area", "plant_seeds", "water_crops",
    "harvest_crops", "clear_area", "fish", "fishing_spots",
}

UI_ACTIONS = {
    "Message", "Notes", "Letter", "NPCMessage", "Billboard", "TownMailbox", "Mailbox",
    "DropBox", "Garbage", "Trash", "Dialogue", "Shop", "Buy", "JojaShop", "BuyBackpack",
    "Buy Animal", "Buy Random Furniture", "HospitalShop", "AdventureShop", "ClubShop",
    "Bookseller", "DesertEggShop", "DesertVendor", "DesertFood", "IceCreamStand",
    "Saloon", "Concessions", "TravelingMerchant", "ClubSeller", "BuyQiCoins",
    "QiGemShop", "DesertMakeover", "MakeoverBox", "Tailoring", "DyePot", "Jukebox",
    "TV", "kitchen", "Gourmand", "Crystal", "CrystalCaveActivate", "PrizeMachine",
    "CraneGame", "ClubSlots", "ClubCards", "Arcade_Prairie", "Arcade_Minecart",
}
TRAVEL_ACTIONS = {
    "Warp", "Door", "LockedDoorWarp", "MagicWarp", "ConditionalDoor", "Mine",
    "MineElevator", "Elevator", "MinecartTransport", "DesertBus", "BoatTicket",
    "BoatTunnel", "WarpBoatTunnel", "LeaveIsland", "Theater_Doors", "Theater_Exit",
    "Taxi", "Warp_Sunroom_Door", "WarpCommunityCenter", "WarpWomensLocker",
    "WarpMensLocker", "SkullDoor", "ForestPylon", "MagicWarp",
}
SPECIAL_FALLBACK = {
    "Grandpa", "GrandpaMasteryNote", "Sleep", "Sleep2", "MasteryRoom",
    "MasteryCave_Foraging", "MasteryCave_Farming", "MasteryCave_Fishing",
    "MasteryCave_Combat", "MasteryCave_Mining", "MasteryCave_Pedestal",
    "QiChallengeBoard", "WitchCaveBlock", "DwarfGrave", "EvilShrineCenter",
    "EvilShrineLeft", "EvilShrineRight", "MagicInk", "WizardHatch", "WizardBook",
    "WizardShrine", "Starpoint", "BananaShrine", "Yoba", "DogStatue", "Jukebox",
    "Rearranged", "Rearrange", "FieldOfficeDesk", "FieldOfficeSurvey",
}

DATA_DOMAIN = {
    "Objects": ("items", "物品使用/送礼/放置/出货"),
    "BigCraftables": ("machines", "大型物/机器放置"),
    "Machines": ("machines", "机器放料/取产物"),
    "Crops": ("farming", "播种/浇水/收获"),
    "FruitTrees": ("farming", "果树"),
    "WildTrees": ("farming", "砍树/树液"),
    "Shops": ("shop", "买卖/背包/动物/升级"),
    "Characters": ("npc", "对话/送礼/日程"),
    "NPCGiftTastes": ("npc", "礼物偏好"),
    "Quests": ("quest", "接取/完成"),
    "SpecialOrders": ("quest", "特殊订单"),
    "mail": ("mail", "信件"),
    "CraftingRecipes": ("craft", "制作"),
    "CookingRecipes": ("cook", "烹饪"),
    "Fish": ("fishing", "钓鱼"),
    "Monsters": ("combat", "战斗"),
    "Tools": ("tool", "工具使用"),
    "Weapons": ("combat", "武器"),
    "Buildings": ("build", "建造"),
    "HomeRenovations": ("build", "农舍改造"),
    "Festivals__FestivalDates": ("festival", "节日日期"),
    "Minecarts": ("travel", "矿车"),
    "TriggerActions": ("trigger", "进入地点触发"),
    "Bundles": ("bundle", "社区中心"),
    "RandomBundles": ("bundle", "随机收集包"),
    "Pets": ("animal", "宠物"),
    "FarmAnimals": ("animal", "动物"),
    "SecretNotes": ("quest", "秘密纸条"),
    "Movies": ("movie", "电影院"),
    "TV__CookingChannel": ("tv", "电视烹饪"),
    "TV__TipChannel": ("tv", "电视提示"),
    "Achievements": ("meta", "成就"),
    "Buffs": ("meta", "buff"),
    "Concessions": ("shop", "节日小吃"),
    "ConcessionTastes": ("npc", "小吃偏好"),
    "LostItemsShop": ("shop", "失物商店"),
    "MuseumRewards": ("museum", "博物馆奖励"),
    "FishPondData": ("animal", "鱼塘"),
    "GiantCrops": ("farming", "巨大作物"),
    "Fences": ("place", "围栏"),
    "Furniture": ("place", "家具"),
    "FloorsAndPaths": ("place", "地板/路径"),
    "Wallpapers": ("place", "墙纸"),
    "Boots": ("equip", "靴子"),
    "hats": ("equip", "帽子"),
    "Shirts": ("equip", "衣服"),
    "Pants": ("equip", "裤子"),
    "Trinkets": ("equip", "饰品"),
    "TailoringRecipes": ("craft", "缝纫"),
    "Mannequins": ("place", "人体模型"),
    "AquariumFish": ("fish", "鱼缸"),
    "MoviesReactions": ("movie", "电影反应"),
    "IncomingPhoneCalls": ("phone", "电话"),
    "PassiveFestivals": ("festival", "被动节日"),
    "Locations": ("meta", "地点数据"),
    "LocationContexts": ("meta", "地点上下文"),
    "WorldMap": ("meta", "世界地图"),
    "Powers": ("meta", "能力"),
    "RandomBundles": ("bundle", "随机收集包"),
    "AdditionalFarms": ("meta", "农场类型"),
    "AdditionalLanguages": ("non_interactive", "语言"),
    "AudioChanges": ("non_interactive", "音频"),
    "animationDescriptions": ("non_interactive", "动画"),
    "HairData": ("non_interactive", "发型"),
    "JukeboxTracks": ("non_interactive", "音乐"),
    "PaintData": ("non_interactive", "涂装"),
    "ChairTiles": ("non_interactive", "椅子贴图"),
    "AdditionalWallpaperFlooring": ("place", "墙纸/地板"),
    "Achievements": ("meta", "成就"),
    "EngagementDialogue": ("npc", "订婚对话"),
    "ExtraDialogue": ("npc", "额外对话"),
}


def tool_status(name: str):
    if name in MOTION_TOOLS:
        return "motion", "MoveDecision/TravelMD"
    if name in TASK_TOOLS:
        return "task", "MineTask/FarmTask/Fishing"
    if name in UI_CONTROL_TOOLS:
        return "ui_control", "controller/UI 直连"
    if name in MULTIPLAYER_TOOLS:
        return "multiplayer_only", "联机，未接入"
    if name in EXECUTOR_TOOLS:
        return "executor", "StardewExecutorV2 primitive"
    return "mod_only", "Mod 已注册，Python 执行层未接"


def action_status(prefix: str):
    kind = classify_action(prefix)
    if kind == "travel":
        return "travel_handler", "action_router:travel → interact/cross_warp"
    if kind == "shop":
        return "shop_handler", "action_router:shop → interact + UI"
    if kind == "ui":
        return "ui_handler", "action_router:ui → interact + UI"
    return "generic_interact", "action_router:generic_interact → interact"


def main():
    inv = json.loads(INV.read_text(encoding="utf-8"))
    tools = []
    for t in inv["mod_tools"]:
        st, handler = tool_status(t["name"])
        tools.append({"id": f"tool:{t['name']}", "name": t["name"], "kind": "tool",
                      "status": st, "handler": handler, "description": t["description"][:160]})

    actions = []
    for prefix, count in inv["tile_interactions"]["prefix_counts"]:
        st, handler = action_status(prefix)
        actions.append({"id": f"action:{prefix}", "name": prefix, "kind": "action",
                        "status": st, "handler": handler, "occurrences": int(count)})

    data = []
    for p in sorted((ROOT / "datasets" / "real_world" / "game_data").glob("Data__*.json")):
        name = p.stem[len("Data__"):]
        if name.startswith("Events__"):
            domain, desc = "event", "事件脚本/分支"
        elif name.startswith("Festivals__"):
            domain, desc = "festival", "节日脚本/日期"
        elif name == "MonsterSlayerQuests":
            domain, desc = "quest", "怪物讨伐任务"
        elif name == "MakeoverOutfits":
            domain, desc = "character", "换装 UI"
        else:
            domain, desc = DATA_DOMAIN.get(name, ("unclassified", "未分类 Data 表"))
        st = "non_interactive" if domain == "non_interactive" else ("data_handler" if domain != "unclassified" else "unmapped")
        data.append({"id": f"data:{name}", "name": name, "kind": "data", "status": st,
                     "domain": domain, "handler": desc})

    def summary(rows):
        return dict(Counter(r["status"] for r in rows))

    reg = {
        "version": 1,
        "source": inv["source"],
        "summary": {"tools": summary(tools), "actions": summary(actions), "data": summary(data)},
        "tools": tools, "actions": actions, "data": data,
    }
    OUT_JSON.write_text(json.dumps(reg, ensure_ascii=False, indent=1), encoding="utf-8")

    lines = ["# 交互覆盖表（冻结版 v1）\n",
             "生成：`scripts/tools/build_interaction_registry.py`；每个条目必须有 status/handler。\n\n",
             "## 总览\n",
             f"- 工具：{len(tools)}；{reg['summary']['tools']}\n",
             f"- Action 前缀：{len(actions)}；{reg['summary']['actions']}\n",
             f"- Data 表：{len(data)}；{reg['summary']['data']}\n\n",
             "## 工具缺口（Mod 已注册、Python 未接）\n"]
    gaps = [r["name"] for r in tools if r["status"] == "mod_only"]
    lines.append("、".join(f"`{x}`" for x in gaps) + "\n\n")
    lines.append("## Action 通用交互（无专门分支，统一走 interact）\n")
    fb = [r["name"] for r in actions if r["status"] == "generic_interact"]
    lines.append(f"{len(fb)} 个：" + "、".join(f"`{x}`" for x in fb[:80]) + ("……\n\n" if len(fb) > 80 else "\n\n"))
    lines.append("## Data 未分类表\n")
    un = [r["name"] for r in data if r["status"] == "unmapped"]
    lines.append("、".join(f"`{x}`" for x in un) + "\n\n")
    lines.append("## 全部工具状态\n")
    lines.append("| 工具 | 状态 | 执行层 |\n|---|---|---|\n")
    for r in tools:
        lines.append(f"| `{r['name']}` | {r['status']} | {r['handler']} |\n")
    lines.append("\n## 全部 Action 状态\n")
    lines.append("| 前缀 | 次数 | 状态 |\n|---|---:|---|\n")
    for r in actions:
        lines.append(f"| `{r['name']}` | {r['occurrences']} | {r['status']} |\n")
    lines.append("\n## 全部 Data 表状态\n")
    lines.append("| 表 | 状态 | domain |\n|---|---|---|\n")
    for r in data:
        lines.append(f"| `Data/{r['name']}` | {r['status']} | {r['domain']} |\n")
    OUT_MD.write_text("".join(lines), encoding="utf-8")
    print("wrote", OUT_JSON, OUT_MD)
    print("summary", reg["summary"])
    print("tool gaps", len(gaps), "action fallback", len(fb), "data unmapped", len(un))


if __name__ == "__main__":
    main()
