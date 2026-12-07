# -*- coding: utf-8 -*-
"""从真实代码/导出的游戏数据生成交互清单（可重复运行）。

输入：
- game_mod/Tools.cs（插件真实可执行工具）
- datasets/real_world/game_data/*.json（游戏 Content 的 123 张 Data 表）
- datasets/real_world/maps/*.json（87 张实际地点的逐格属性/对象）
- datasets/real_world/all_maps/*.json（259 张 Maps 资产）

输出：
- docs/interactions_inventory.json
- docs/INTERACTIONS_INVENTORY.md
"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "datasets" / "real_world" / "game_data"
MAPS = ROOT / "datasets" / "real_world" / "maps"
ALL_MAPS = ROOT / "datasets" / "real_world" / "all_maps"
OUT_JSON = ROOT / "docs" / "interactions_inventory.json"
OUT_MD = ROOT / "docs" / "INTERACTIONS_INVENTORY.md"


def load(p: Path):
    d = json.loads(p.read_text(encoding="utf-8"))
    return d.get("data", d) if isinstance(d, dict) else d


def count_table(name: str):
    p = DATA / f"Data__{name}.json"
    if not p.exists():
        return None
    d = json.loads(p.read_text(encoding="utf-8"))
    return int(d.get("count") or len(d.get("data") or d) or 0)


def tools():
    s = (ROOT / "game_mod" / "Tools.cs").read_text(encoding="utf-8")
    rows = []
    for m in re.finditer(r'Add\("([a-z0-9_]+)"\s*,\s*"((?:[^"\\]|\\.)*)"', s):
        rows.append({"name": m.group(1), "description": m.group(2).replace('\\"', '"')})
    return rows


def tile_actions():
    total = 0
    prefixes = Counter()
    raw = Counter()
    maps = 0
    for p in sorted(MAPS.glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))["location"]
        except Exception:
            continue
        maps += 1
        for t in d.get("tile_properties") or []:
            for key in ("Action", "TouchAction"):
                val = (t.get("props") or {}).get(key)
                if not val:
                    continue
                total += 1
                raw[str(val)] += 1
                prefixes[str(val).split()[0]] += 1
    return maps, total, prefixes, raw


def main():
    ts = tools()
    maps, action_total, prefixes, raw = tile_actions()
    counts = {n: count_table(n) for n in (
        "Objects", "BigCraftables", "Machines", "Crops", "FruitTrees", "WildTrees",
        "Shops", "Characters", "NPCGiftTastes", "Quests", "SpecialOrders", "mail",
        "CraftingRecipes", "CookingRecipes", "Fish", "Monsters", "Tools", "Weapons",
        "Buildings", "HomeRenovations", "Festivals__FestivalDates", "Minecarts",
        "TriggerActions", "RandomBundles", "Bundles", "Pets", "FarmAnimals",
        "SecretNotes", "Movies", "TV__CookingChannel", "TV__TipChannel",
    )}
    objects = load(DATA / "Data__Objects.json")
    obj_types = Counter(str(v.get("Type") or "") for v in objects.values())
    shops = load(DATA / "Data__Shops.json")
    shop_items = 0
    for v in (shops or {}).values():
        items = v.get("Items") or []
        shop_items += len(items)
    events = 0
    event_files = 0
    for p in DATA.glob("Data__Events__*.json"):
        event_files += 1
        d = load(p)
        events += len(d or {})
    festivals = sum(1 for p in DATA.glob("Data__Festivals__*.json"))
    inv = {
        "source": {
            "tools_cs": "game_mod/Tools.cs",
            "data_tables": len(list(DATA.glob("Data__*.json"))),
            "maps_exported": maps,
            "maps_assets": len(list(ALL_MAPS.glob("*.json"))),
        },
        "mod_tools": ts,
        "tile_interactions": {
            "total_entries": action_total,
            "unique_raw": len(raw),
            "prefix_counts": prefixes.most_common(),
            "sample_raw": raw.most_common(40),
        },
        "data_counts": counts,
        "objects": {"count": len(objects), "type_counts": obj_types.most_common()},
        "shops": {"count": len(shops or {}), "item_entries": shop_items},
        "events": {"files": event_files, "scripts": events},
        "festivals": festivals,
    }
    OUT_JSON.write_text(json.dumps(inv, ensure_ascii=False, indent=1), encoding="utf-8")

    lines = []
    lines.append("# 星露谷交互总清单（从真实代码/数据生成）\n")
    lines.append("生成脚本：`scripts/tools/inventory_interactions.py`\n")
    lines.append("## 数据规模\n")
    lines.append(f"- 插件可执行工具：**{len(ts)}** 个（`game_mod/Tools.cs`）\n")
    lines.append(f"- 导出的游戏 Data 表：**{len(list(DATA.glob('Data__*.json')))}** 张\n")
    lines.append(f"- 实际地点地图：**{maps}** 张；原始 Maps 资产：**{len(list(ALL_MAPS.glob('*.json')))}** 张\n")
    lines.append(f"- 地图 Action/TouchAction 条目：**{action_total}** 个；唯一动作前缀：**{len(prefixes)}** 种\n")
    lines.append(f"- Data/Objects：**{len(objects)}** 个；Data/Shops：**{len(shops or {})}** 家 / **{shop_items}** 条商品\n")
    lines.append(f"- 事件脚本：**{events}** 段（{event_files} 张事件表）；节日数据：**{festivals}** 张\n\n")

    lines.append("## A. 插件真实可执行工具（57）\n")
    lines.append("| 工具 | 说明 |\n|---|---|\n")
    for t in ts:
        lines.append(f"| `{t['name']}` | {t['description'][:90].replace('|', '/')} |\n")

    lines.append("\n## B. 地图 Action/TouchAction 前缀\n")
    lines.append("| 前缀 | 出现次数 | 含义/覆盖 |\n|---|---:|---|\n")
    meaning = {
        "Warp": "换图/门/楼梯", "TouchAction": "踩上去触发", "Action": "点击/互动",
        "Message": "看板/告示文本", "NPCMessage": "NPC 专属对话", "Buy": "商店/购买",
        "Shop": "商店", "JojaShop": "Joja 商店", "BuyBackpack": "背包升级",
        "Buy Animal": "买动物", "Buy Random Furniture": "随机家具", "Arcade": "街机",
        "Mine": "矿洞入口/电梯", "Elevator": "矿洞电梯", "Door": "门",
        "LockedDoorWarp": "上锁门", "Taxi": "巴士", "Grandpa": "爷爷评估",
        "Sewer": "下水道", "TV": "电视", "Letter": "信件", "Dialogue": "对话",
        "Fishing": "钓鱼点", "Trash": "垃圾桶", "Mailbox": "邮箱",
    }
    for k, n in prefixes.most_common():
        lines.append(f"| `{k}` | {n} | {meaning.get(k, '游戏 Action 脚本')} |\n")

    lines.append("\n## C. 游戏数据覆盖的交互面\n")
    lines.append("| 表 | 数量 | 对应交互 |\n|---|---:|---|\n")
    table_desc = {
        "Objects": "物品：吃/送/种/放置/加工/出货", "BigCraftables": "大型可放置物/机器",
        "Machines": "机器加工规则", "Crops": "作物：播种/浇水/收获", "FruitTrees": "果树",
        "WildTrees": "野生树：砍伐/树液", "Shops": "商店买卖", "Characters": "NPC 对话/送礼/日程",
        "NPCGiftTastes": "NPC 礼物偏好", "Quests": "任务接取/完成", "SpecialOrders": "特殊订单",
        "mail": "邮件/信件", "CraftingRecipes": "制作", "CookingRecipes": "烹饪",
        "Fish": "钓鱼", "Monsters": "战斗", "Tools": "工具使用", "Weapons": "武器",
        "Buildings": "建造/升级建筑", "HomeRenovations": "农舍改造",
        "Festivals__FestivalDates": "节日日期", "Minecarts": "矿车",
        "TriggerActions": "进入地点触发动作", "Bundles": "社区中心收集包",
        "RandomBundles": "随机收集包", "Pets": "宠物", "FarmAnimals": "动物：抚摸/喂/收",
        "SecretNotes": "秘密纸条", "Movies": "电影院", "TV__CookingChannel": "电视烹饪",
        "TV__TipChannel": "电视提示",
    }
    for k, v in counts.items():
        if v is not None:
            lines.append(f"| `Data/{k}` | {v} | {table_desc.get(k, '')} |\n")

    lines.append("\n## D. 对象类型分布（Data/Objects）\n")
    lines.append("| Type | 数量 |\n|---|---:|\n")
    for k, n in obj_types.most_common():
        lines.append(f"| {k or '(空)'} | {n} |\n")

    lines.append("\n## E. 目前执行层没有覆盖的交互\n")
    lines.append("- `Data/Objects` 里 807 个物品的“具体使用效果”没有统一原语；现在只有 eat/place/ship/gift/seed 等少数。\n")
    lines.append("- `upgrade_tool` / `upgrade_house` 在 Mod 里有工具，但 `PRIMITIVE_TO_TOOL` 没映射，WT 输出也执行不了。\n")
    lines.append("- `BuyBackpack` 只是柜台 Action，没有 `buy_backpack` 原语；NPC 不会主动升级背包。\n")
    lines.append("- 机器（Data/Machines、BigCraftables）没有通用“放原料→取产物”任务。\n")
    lines.append("- 家具/墙纸/地板/帽子/衣服/鱼缸/电影院等装饰交互没有任务层。\n")
    lines.append("- 任务板、信箱、电视、矿车、垃圾桶等地图 Action 只有零散工具覆盖。\n")
    lines.append("- 节日/事件脚本里的分支选择只靠 UI LLM，缺事件命令级建模。\n")

    OUT_MD.write_text("".join(lines), encoding="utf-8")
    print("wrote", OUT_JSON, OUT_MD)
    print("tools", len(ts), "data", len(list(DATA.glob("Data__*.json"))), "maps", maps,
          "actions", action_total, "prefixes", len(prefixes))


if __name__ == "__main__":
    main()
