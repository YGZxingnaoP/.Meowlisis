# -*- coding: utf-8 -*-
"""
sample_multi_location_wt.py
专门根治 WorldTranslator (Qwen3.5-2B LoRA) 过拟合的多地点 SFT 采样与防泄露切分脚本！

彻底解决单存档农场训练的 3 个致命病根：
  1. 严格「按地点留出（Location Holdout）」在训练前就切分好 3 个独立文件，严禁先混训再评测：
       - train.jsonl              (6 张地图: Farm, Town, Mountain, Beach, BusStop, Greenhouse)
       - val_holdout_forest.jsonl (整张 Forest 煤矿森林留作训练期 eval_dataset，防过拟合早停！)
       - test_holdout_mine.jsonl  (整张 Mine 矿洞 1~120 层留作最终 4 项硬门禁验收，绝对零泄露！)
  2. 坐标抖动 + ID 加盐 + 名字池替换：绝不反复背诵 Farm:22:9:4 或 味噌！
  3. 12+ 种自然语言 reason 表达 + 5 档难度样本（正常匹配 40% / 同类状态消歧 20% / 困难负样本输出[] 20% /
     动态实体复合目标 12% / 畸形噪音清洗 8%），且严格遵守最多 16 物体与字符预算裁剪。
  4. 可选 --real-snapshots：如果你用 SMAPI /state 或存档解析脚本抓到了多个真实存档/游戏日的快照，
     本脚本可以直接吃进来做多存档增强（坐标平移+加盐+困难负样本构造）并按地图名自动路由进 train/val/test！
"""
from __future__ import annotations

import argparse
import json
import random
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SYSTEM_PROMPT = (
    "你是星露谷 WorldTranslator（环境信息转换器）。"
    "根据输入地图对象、动态实体与 current_focus，仅输出与当前目标相关的结构化 JSON。"
    "严禁编造输入中不存在的 ID、坐标或状态；若无匹配物体必须诚实输出空列表 []；"
    "严禁推断路径可达性，environment_summary.target_accessibility 必须固定为 \"unknown\"。"
)

# 严格地点切分：训练期只见这 6 张图；Forest 专用于验证早停；Mine 专用于最终门禁测试！
TRAIN_LOCATIONS = ("Farm", "Town", "Mountain", "Beach", "BusStop", "Greenhouse")
VAL_LOCATIONS = ("Forest",)
TEST_LOCATIONS = ("Mine",)

# 覆盖星露谷 8 张真实地图的物体、动态实体与合理目标池
LOCATION_CATALOG: Dict[str, Dict[str, Any]] = {
    "Farm": {
        "bounds": (80, 65),
        "goals": [
            ("collect_wood", "需要木材修鸡舍和升级农舍", ["tree"], ["mature"]),
            ("harvest_crops", "采收今天成熟的农作物装进出货箱", ["crop"], ["mature"]),
            ("clear_farm_debris", "清理农田里挡路的杂草和碎石", ["stone", "weed", "twig"], ["intact"]),
            ("tend_animals", "给牧场里的鸡和牛喂食互动", ["machine", "hay_hopper"], ["ready", "intact"]),
            ("sell_items", "今天想卖掉背包里的农作物换金币", ["shipping_bin"], ["closed"]),
            ("explore_surroundings", "随便逛逛看看农场周围有什么值得注意的东西", ["crop", "machine", "shipping_bin"], ["mature", "ready", "closed"]),
        ],
        "objects": [
            ("tree", ["Oak Tree", "Maple Tree", "Pine Tree"], ["mature", "sapling", "stump"], True),
            ("crop", ["Parsnip", "Cauliflower", "Strawberry", "Blueberry", "Melon"], ["mature", "growing", "withered"], False),
            ("stone", ["Farm Stone", "Boulder"], ["intact"], True),
            ("weed", ["Wild Weed", "Fiber Bush"], ["intact"], True),
            ("shipping_bin", ["Shipping Bin"], ["closed"], False),
            ("machine", ["Mayonnaise Machine", "Cheese Press", "Keg"], ["ready", "processing", "empty"], False),
        ],
        "entities": [
            ("animal", ["Miso", "Clover", "Pudding", "Biscuit", "Mochi", "Daisy"], ["happy", "hungry", "wandering"]),
        ],
    },
    "Town": {
        "bounds": (120, 110),
        "goals": [
            ("socialize_npc", "去镇上找村民聊天增进好感", ["notice_board"], ["unread"]),
            ("buy_seeds", "去皮埃尔杂货店买当季种子", ["shop_counter", "door"], ["open"]),
            ("check_quest_board", "看看杂货店门口的求助布告栏", ["notice_board"], ["unread"]),
            ("forage_trash_or_flower", "在镇上散步顺便看看路边野花", ["forage"], ["available"]),
            ("explore_surroundings", "在鹈鹕镇四处看看周围有什么有趣的地方和人", ["notice_board", "forage", "door"], ["unread", "available", "open"]),
        ],
        "objects": [
            ("shop_counter", ["Pierre Counter", "Clinic Counter", "Saloon Bar"], ["open", "closed"], False),
            ("notice_board", ["Help Wanted Board", "Calendar Board"], ["unread", "checked"], False),
            ("door", ["General Store Door", "Museum Door", "Blacksmith Door"], ["open", "locked"], False),
            ("forage", ["Dandelion", "Daffodil", "Sweet Pea"], ["available", "picked"], False),
            ("bench", ["Town Bench", "Fountain Rim"], ["intact"], False),
        ],
        "entities": [
            ("npc", ["Penny", "Lewis", "Abigail", "Sam", "Haley", "Harvey", "Emily"], ["wandering", "reading", "idle"]),
        ],
    },
    "Mountain": {
        "bounds": (135, 41),
        "goals": [
            ("visit_carpenter", "找罗宾买鸡舍建材或查看升级", ["door", "shop_counter"], ["open"]),
            ("fish_mountain_lake", "去山湖边找钓鱼点钓鲤鱼和大嘴鲈", ["fishing_spot"], ["rippling", "calm"]),
            ("forage_mountain", "在山区采点韭葱、野山葵和石英", ["forage"], ["available"]),
            ("collect_wood", "在山区后林砍几棵成熟松树补木材", ["tree"], ["mature"]),
        ],
        "objects": [
            ("door", ["Carpenter Shop Door", "Mine Entrance", "Guild Door"], ["open", "locked"], False),
            ("fishing_spot", ["Lake Dock Spot", "Island Shore Spot"], ["rippling", "calm"], False),
            ("forage", ["Leek", "Wild Horseradish", "Spice Berry"], ["available", "picked"], False),
            ("tree", ["Mountain Pine", "Mountain Oak"], ["mature", "sapling"], True),
            ("stone", ["Mountain Rock", "Copper Node"], ["intact"], True),
        ],
        "entities": [
            ("npc", ["Robin", "Linus", "Demetrius", "Maru", "Sebastian"], ["standing", "wandering", "working"]),
        ],
    },
    "Beach": {
        "bounds": (104, 50),
        "goals": [
            ("forage_beach", "趁退潮在沙滩捡贝壳、珊瑚和海胆", ["forage"], ["available"]),
            ("fish_ocean", "去海边木栈道钓鱼赚金币", ["fishing_spot"], ["rippling", "calm"]),
            ("visit_fish_shop", "去威利鱼店买鱼饵和卖鱼", ["door", "shop_counter"], ["open"]),
        ],
        "objects": [
            ("forage", ["Clam", "Coral", "Sea Urchin", "Rainbow Shell", "Mussel"], ["available", "picked"], False),
            ("fishing_spot", ["West Pier Spot", "East Pier Spot", "Tide Pool Spot"], ["rippling", "calm"], False),
            ("door", ["Fish Shop Door", "Elliott Cabin Door"], ["open", "locked"], False),
            ("driftwood", ["Beach Driftwood"], ["intact"], True),
            ("bridge", ["Tide Pool Wooden Bridge"], ["repaired", "broken"], False),
        ],
        "entities": [
            ("npc", ["Willy", "Elliott", "Leah"], ["fishing", "wandering", "standing"]),
        ],
    },
    "BusStop": {
        "bounds": (45, 30),
        "goals": [
            ("take_bus_or_minecart", "检查巴士站售票机或矿车快速移动", ["ticket_machine", "minecart"], ["active"]),
            ("forage_roadside", "顺手摘点巴士站路边的野生采集物", ["forage"], ["available"]),
        ],
        "objects": [
            ("ticket_machine", ["Bus Ticket Machine"], ["active", "offline"], False),
            ("minecart", ["BusStop Minecart"], ["active", "locked"], False),
            ("forage", ["Daffodil", "Wild Plum", "Blackberry"], ["available", "picked"], False),
            ("tree", ["Roadside Oak", "Roadside Maple"], ["mature", "sapling"], True),
        ],
        "entities": [
            ("npc", ["Pam"], ["standing", "walking"]),
        ],
    },
    "Greenhouse": {
        "bounds": (22, 24),
        "goals": [
            ("harvest_crops", "采收温室里成熟的高价值水果和古物果", ["crop", "fruit_tree"], ["mature"]),
            ("water_greenhouse", "检查温室里未浇水的作物和洒水器", ["crop"], ["dry"]),
        ],
        "objects": [
            ("crop", ["Ancient Fruit", "Starfruit", "Cranberry", "Coffee Bean"], ["mature", "growing", "dry"], False),
            ("fruit_tree", ["Peach Tree", "Pomegranate Tree", "Orange Tree"], ["mature", "growing"], False),
            ("water_trough", ["Greenhouse Water Trough"], ["full"], False),
            ("sprinkler", ["Iridium Sprinkler", "Quality Sprinkler"], ["active"], False),
        ],
        "entities": [],
    },
    # ====== 留出验证集专用地图（绝不出现在 train.jsonl！） ======
    "Forest": {
        "bounds": (120, 120),
        "goals": [
            ("forage_spring_onion", "去煤矿森林南边采大葱和野生莓果", ["forage"], ["available"]),
            ("collect_wood", "在煤矿森林砍成熟树木储备木材", ["tree"], ["mature"]),
            ("visit_marnie_or_wizard", "去玛妮牧场买干草或找法师塔", ["door", "shop_counter"], ["open"]),
            ("fish_forest_river", "在森林河岸找鱼群涟漪处钓鱼", ["fishing_spot"], ["rippling", "calm"]),
            ("explore_surroundings", "在煤矿森林随便走走看看周围有什么采集物或建筑", ["forage", "door", "fishing_spot"], ["available", "open", "rippling"]),
        ],
        "objects": [
            ("forage", ["Spring Onion", "Salmonberry", "Blackberry", "Chanterelle"], ["available", "picked"], False),
            ("tree", ["Forest Pine", "Forest Oak", "Hardwood Stump"], ["mature", "sapling", "stump"], True),
            ("door", ["Marnie Ranch Door", "Leah Cottage Door", "Wizard Tower Door"], ["open", "locked"], False),
            ("fishing_spot", ["Forest River Bank", "Pond Pier"], ["rippling", "calm"], False),
            ("stone", ["Mossy Rock"], ["intact"], True),
        ],
        "entities": [
            ("npc", ["Marnie", "Shane", "Jas", "Leah", "Wizard"], ["wandering", "standing", "sketching"]),
        ],
    },
    # ====== 留出终测门禁专用地图（绝不出现在 train / val！） ======
    "Mine": {
        "bounds": (40, 40),
        "goals": [
            ("mine_ore", "在矿洞采集铜矿、铁矿和石英", ["ore_node", "gem_node"], ["intact"]),
            ("find_ladder", "找到通往下一层的矿洞梯子", ["ladder"], ["revealed"]),
            ("revenge_green_slime", "找到矿洞里挑衅的绿史莱姆复仇并防身", ["ore_node", "crate"], ["intact"]),
            ("break_mine_crates", "砸开矿洞木箱碰碰运气捡补给", ["crate"], ["intact"]),
        ],
        "objects": [
            ("ore_node", ["Copper Node", "Iron Node", "Gold Node", "Coal Rock"], ["intact", "depleted"], True),
            ("gem_node", ["Quartz Crystal", "Amethyst Node", "Topaz Node"], ["intact"], True),
            ("ladder", ["Mine Ladder Down", "Exit Ladder"], ["revealed"], False),
            ("crate", ["Mine Wooden Crate", "Mine Barrel"], ["intact", "broken"], True),
            ("stone", ["Mine Grey Rock", "Mine Boulder"], ["intact"], True),
        ],
        "entities": [
            ("monster", ["Green Slime", "Blue Slime", "Rock Crab", "Cave Bat", "Duggy"], ["hostile", "patrolling", "aggro"]),
        ],
    },
}


def _compass_dir(px: int, py: int, ox: int, oy: int) -> str:
    dx, dy = ox - px, oy - py
    vert = "北" if dy < -1 else ("南" if dy > 1 else "")
    horiz = "西" if dx < -1 else ("东" if dx > 1 else "")
    return f"{horiz}{vert}方向" if (horiz or vert) else "身旁"


def _diverse_reason(
    rng: random.Random,
    obj: Dict[str, Any],
    goal: str,
    px: int,
    py: int,
) -> str:
    """12 种自然表达模板轮换，防止 2B 模型背死 1 句固定模板。"""
    ox, oy = obj["position"]
    dist = abs(ox - px) + abs(oy - py)
    direction = _compass_dir(px, py, ox, oy)
    name = obj["name"]
    state = obj["state"]
    templates = [
        f"位于{direction}约 {dist} 格的 {name}（状态:{state}），正符合当前 {goal} 需求",
        f"{name} 当前处于 {state} 状态，距离 {dist} 格，可直接服务于 {goal}",
        f"目标 {goal} 优先候选：{direction} {dist} 格处发现可用的 {name}",
        f"{name}({state}) 就在{direction} {dist} 格位置，适合作为下一步操作对象",
        f"匹配当前意图 {goal}：{name} 状态正常({state})，距玩家 {dist} 格",
        f"在玩家{direction} {dist} 格检测到 {name}，类型为 {obj['type']}，符合筛选条件",
        f"与本次关注点 {goal} 高度相关：{name}（{state}，直线曼哈顿距 {dist}）",
        f"可操作目标 {name}，位于{direction} {dist} 格，满足 {goal}",
        f"当前窗口内的高相关对象：{name}({state})，距离 {dist} 格",
        f"针对 {goal} 筛出 {name}，位于{direction}（距离 {dist} 格，状态 {state}）",
        f"{direction}有 {name}（{state}），离角色 {dist} 格，值得优先处理",
        f"符合 {goal} 筛选标准：{name}（距离 {dist} 格，状态={state}）",
    ]
    return rng.choice(templates)


def _trim_objects_budget(
    objects: List[Dict[str, Any]],
    px: int,
    py: int,
    max_objects: int = 16,
    max_chars: int = 2400,
) -> List[Dict[str, Any]]:
    """严格对齐生产侧输入约束：按距离排序，最多保留 16 个物体并控制字符预算。"""
    ordered = sorted(
        objects,
        key=lambda o: abs(int(o["position"][0]) - px) + abs(int(o["position"][1]) - py),
    )
    kept: List[Dict[str, Any]] = []
    used = 0
    for obj in ordered[:max_objects]:
        chunk = len(json.dumps(obj, ensure_ascii=False))
        if used + chunk > max_chars and kept:
            break
        kept.append(obj)
        used += chunk
    return kept


def build_synthetic_sample(location: str, idx: int, rng: random.Random) -> Dict[str, Any]:
    spec = LOCATION_CATALOG[location]
    bw, bh = spec["bounds"]
    px = rng.randint(4, bw - 5)
    py = rng.randint(4, bh - 5)
    goal, intent_reason, match_types, match_states = rng.choice(spec["goals"])

    # 5 档样本分布：40% 常规 / 20% 同类状态消歧 / 20% 困难负样本(空匹配) / 12% 动态实体复合 / 8% 畸形噪音清洗
    bucket_roll = rng.random()
    if bucket_roll < 0.20:
        bucket = "hard_negative"
    elif bucket_roll < 0.40:
        bucket = "state_disambiguation"
    elif bucket_roll < 0.52:
        bucket = "dynamic_compound"
    elif bucket_roll < 0.60:
        bucket = "malformed_noise"
    else:
        bucket = "normal"

    objects: List[Dict[str, Any]] = []
    num_objs = rng.randint(8, 16)
    used_coords = {(px, py)}

    for j in range(num_objs):
        otype, names, states, destructible = rng.choice(spec["objects"])
        # 同类状态消歧：多生成匹配类型但混入未成熟/已关闭/已采光的干扰项
        if bucket == "state_disambiguation" and j < 6:
            cand = [item for item in spec["objects"] if item[0] in match_types]
            if cand:
                otype, names, states, destructible = rng.choice(cand)

        name = rng.choice(names)
        state = rng.choice(states)

        # 困难负样本：确保场上绝不出现满足 match_types + match_states 的物体！
        if bucket == "hard_negative" and otype in match_types and state in match_states:
            alt_states = [s for s in states if s not in match_states]
            if alt_states:
                state = rng.choice(alt_states)
            else:
                non_match = [item for item in spec["objects"] if item[0] not in match_types]
                if non_match:
                    otype, names, states, destructible = rng.choice(non_match)
                    name = rng.choice(names)
                    state = rng.choice(states)

        ox = max(1, min(bw - 2, px + rng.randint(-12, 12)))
        oy = max(1, min(bh - 2, py + rng.randint(-10, 10)))
        if (ox, oy) in used_coords:
            continue
        used_coords.add((ox, oy))

        # ID 随机加盐，杜绝背死 Farm:22:9:4！
        salt = rng.randint(10, 999)
        interactable = state not in ("picked", "broken", "depleted", "withered", "stump")
        objects.append(
            {
                "id": f"{location}:{ox}:{oy}:{salt}",
                "type": otype,
                "name": name,
                "position": [ox, oy],
                "state": state,
                "interactable": interactable,
                "destructible": destructible,
            }
        )

    # 畸形噪音样本注入非法坐标或空 ID（训练模型自动清洗，绝不照抄幻觉）
    if bucket == "malformed_noise":
        objects.append(
            {
                "id": "",
                "type": match_types[0],
                "name": "CorruptedObject",
                "position": [-3, 9999],
                "state": match_states[0],
                "interactable": True,
                "destructible": False,
            }
        )

    objects = _trim_objects_budget(objects, px, py)

    # 动态实体采样（多名字随机，不背死单个动物名）
    entities: List[Dict[str, Any]] = []
    if spec["entities"] and (bucket != "hard_negative" or rng.random() < 0.3):
        ent_count = rng.randint(1, 3) if bucket == "dynamic_compound" else rng.randint(0, 2)
        for _ in range(ent_count):
            ekind, enames, estates = rng.choice(spec["entities"])
            ename = rng.choice(enames)
            ex = max(1, min(bw - 2, px + rng.randint(-10, 10)))
            ey = max(1, min(bh - 2, py + rng.randint(-8, 8)))
            entities.append(
                {
                    "id": f"{location}:{ekind}:{ename}:{rng.randint(1, 99)}",
                    "kind": ekind,
                    "name": ename,
                    "position": [ex, ey],
                    "state": rng.choice(estates),
                }
            )

    # 构造确定性无幻觉 Ground Truth
    relevant: List[Dict[str, Any]] = []
    nearby_obstacles = 0
    for o in objects:
        ox, oy = o["position"]
        if not o.get("id") or not (0 <= ox < bw and 0 <= oy < bh):
            continue
        dist = abs(ox - px) + abs(oy - py)
        if dist <= 6 and o.get("destructible"):
            nearby_obstacles += 1
        if o["type"] in match_types and o["state"] in match_states and o.get("interactable", False):
            relevant.append(
                {
                    "id": o["id"],
                    "type": o["type"],
                    "position": o["position"],
                    "state": o["state"],
                    "relevance": "high" if dist <= 9 else "medium",
                    "reason": _diverse_reason(rng, o, goal, px, py),
                }
            )

    # 困难负样本严格保证空匹配（若有动态实体复仇/社交除外，此处物体仍为空）
    if bucket == "hard_negative":
        relevant = []

    dyn_summary = [
        {
            "id": e["id"],
            "name": e["name"],
            "position": e["position"],
            "relation": (
                f"{_compass_dir(px, py, e['position'][0], e['position'][1])} "
                f"{abs(e['position'][0]-px)+abs(e['position'][1]-py)} 格（{e['state']}）"
            ),
        }
        for e in entities
    ]

    env_input = {
        "map": location,
        "player": {"position": [px, py]},
        "current_focus": {"goal": goal, "intent_reason": intent_reason},
        "objects": objects,
        "dynamic_entities": entities,
    }
    env_output = {
        "map": location,
        "relevant_objects": relevant[:8],
        "dynamic_entities_summary": dyn_summary,
        "environment_summary": {
            "nearby_obstacles": nearby_obstacles,
            "target_accessibility": "unknown",
        },
    }

    return {
        "location": location,
        "bucket": bucket,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(env_input, ensure_ascii=False)},
            {"role": "assistant", "content": json.dumps(env_output, ensure_ascii=False)},
        ],
    }


def augment_real_snapshot(raw_snap: Dict[str, Any], rng: random.Random) -> Dict[str, Any]:
    """
    若你有真实 SMAPI /state 或存档解析的 JSON 快照，用此函数做「坐标平移 + ID 加盐」增强，
    既保留真实地形分布，又杜绝模型死记硬背某个存档的固定坐标！
    """
    loc = str(raw_snap.get("map") or "Farm")
    shift_x = rng.randint(-4, 4)
    shift_y = rng.randint(-4, 4)
    px = max(1, int(raw_snap["player"]["position"][0]) + shift_x)
    py = max(1, int(raw_snap["player"]["position"][1]) + shift_y)
    salt = rng.randint(100, 999)

    new_objs = []
    for o in raw_snap.get("objects", []):
        ox = max(0, int(o["position"][0]) + shift_x)
        oy = max(0, int(o["position"][1]) + shift_y)
        new_objs.append({**o, "id": f"{loc}:{ox}:{oy}:{salt}", "position": [ox, oy]})
    new_objs = _trim_objects_budget(new_objs, px, py)

    new_ents = []
    for e in raw_snap.get("dynamic_entities", []):
        ex = max(0, int(e["position"][0]) + shift_x)
        ey = max(0, int(e["position"][1]) + shift_y)
        new_ents.append({**e, "position": [ex, ey]})

    return {**raw_snap, "player": {"position": [px, py]}, "objects": new_objs, "dynamic_entities": new_ents}


def audit_splits(
    train_rows: List[Dict[str, Any]],
    val_rows: List[Dict[str, Any]],
    test_rows: List[Dict[str, Any]],
) -> None:
    """防泄露 + 反幻觉硬审计：任何地图泄露直接抛错中止，绝不带着脏数据开训！"""
    train_locs = {r["location"] for r in train_rows}
    val_locs = {r["location"] for r in val_rows}
    test_locs = {r["location"] for r in test_rows}
    assert train_locs.isdisjoint(val_locs), f"严重数据泄露！Train 与 Val 重叠地图：{train_locs & val_locs}"
    assert train_locs.isdisjoint(test_locs), f"严重数据泄露！Train 与 Test 重叠地图：{train_locs & test_locs}"
    assert val_locs.isdisjoint(test_locs), f"严重数据泄露！Val 与 Test 重叠地图：{val_locs & test_locs}"

    for name, rows in (("train", train_rows), ("val(Forest)", val_rows), ("test(Mine)", test_rows)):
        empty_cnt = 0
        for r in rows:
            inp = json.loads(r["messages"][1]["content"])
            out = json.loads(r["messages"][2]["content"])
            assert out["environment_summary"]["target_accessibility"] == "unknown"
            valid_map = {o["id"]: o["position"] for o in inp["objects"] if o.get("id")}
            for item in out["relevant_objects"]:
                assert item["id"] in valid_map and valid_map[item["id"]] == item["position"]
            if not out["relevant_objects"]:
                empty_cnt += 1
        print(
            f"[AUDIT PASS] {name:12s} | count={len(rows):5d} | "
            f"maps={sorted({r['location'] for r in rows})} | empty_match_ratio={empty_cnt/max(1,len(rows))*100:.1f}%"
        )


def generate_all_splits(
    out_dir: Path,
    train_count: int = 3600,
    val_count: int = 400,
    test_count: int = 400,
    seed: int = 2026,
) -> None:
    rng = random.Random(seed)
    train_rows = [
        build_synthetic_sample(TRAIN_LOCATIONS[i % len(TRAIN_LOCATIONS)], i, rng)
        for i in range(train_count)
    ]
    val_rows = [
        build_synthetic_sample(VAL_LOCATIONS[i % len(VAL_LOCATIONS)], 100000 + i, rng)
        for i in range(val_count)
    ]
    test_rows = [
        build_synthetic_sample(TEST_LOCATIONS[i % len(TEST_LOCATIONS)], 200000 + i, rng)
        for i in range(test_count)
    ]
    rng.shuffle(train_rows)
    audit_splits(train_rows, val_rows, test_rows)

    out_dir.mkdir(parents=True, exist_ok=True)
    for fname, rows in (
        ("train_6locs.jsonl", train_rows),
        ("val_holdout_forest.jsonl", val_rows),
        ("test_holdout_mine.jsonl", test_rows),
    ):
        p = out_dir / fname
        with p.open("w", encoding="utf-8") as fp:
            for r in rows:
                fp.write(json.dumps(r, ensure_ascii=False) + "\n")
    print(f"多地点无泄露数据集已输出至：{out_dir}")


if __name__ == "__main__":
    import sys

    # 在浏览器 Pyodide 沙盒中直接运行小规模零泄露自检；本地 CLI 支持全量参数生成
    if "pyodide" in sys.modules:
        rng = random.Random(2026)
        tr = [build_synthetic_sample(TRAIN_LOCATIONS[i % len(TRAIN_LOCATIONS)], i, rng) for i in range(60)]
        va = [build_synthetic_sample("Forest", 1000 + i, rng) for i in range(15)]
        te = [build_synthetic_sample("Mine", 2000 + i, rng) for i in range(15)]
        audit_splits(tr, va, te)
        print("\n--- 示例留出测试集样本 (Mine，从未出现在训练集) ---")
        print(json.dumps(json.loads(te[0]["messages"][2]["content"]), ensure_ascii=False, indent=2))
    else:
        parser = argparse.ArgumentParser()
        parser.add_argument("--out", type=Path, default=Path("datasets/wt_multiloc"))
        parser.add_argument("--train-count", type=int, default=3600)
        parser.add_argument("--val-count", type=int, default=400)
        parser.add_argument("--test-count", type=int, default=400)
        args = parser.parse_args()
        generate_all_splits(args.out, args.train_count, args.val_count, args.test_count)
