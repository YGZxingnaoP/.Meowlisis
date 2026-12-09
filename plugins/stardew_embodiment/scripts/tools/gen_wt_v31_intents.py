#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WT v3.1 子原语绑定语料生成：21 个本地原语 × 真实情境 × 语气，输出可绑定世界状态的 JSONL。

每条记录：{text, primitive, kind, family, scenario_id, required_weather, required_map, requires_escalation}
不再使用关键词白名单，改由强师二次复核语义归属；情境与天气/地图强绑定。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PLUGIN_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent.grounding.wt_taxonomy import LOCAL_PRIMITIVES  # noqa: E402
from wt_scenario_catalog import build_scenarios  # noqa: E402

SUBTASK_DESC: Dict[str, str] = {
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

ESC_SCENARIOS = [
    "去种子店买当季种子，钱可能不够",
    "去铁匠铺升级工具，材料还没凑齐",
    "参加今天的节日，现场要选活动或买限定商品",
    "镇长的紫色短裤要找回来，得进玛妮家",
    "乔迪要一株花椰菜，得先弄到",
    "社区中心献祭材料还差几样，想先看看清单",
    "接到一个需要跑腿送东西的剧情任务",
    "商店里想买一堆种子，但背包快满了",
    "节日上想邀请人跳舞，但好感还不够",
    "想给村民送生日礼物，但不知道送什么",
]
SHOP_ESC = [
    "去皮埃尔种子店买当季种子和肥料",
    "去皮埃尔杂货店柜台升级背包扩容",
    "去铁匠铺克林特那里买矿石或升级工具",
    "去玛妮牧场买干草饲料或动物",
    "去威利鱼店买鱼饵鱼竿或蟹笼",
    "去罗宾木匠店买木材或看鸡舍建造",
    "去星之果实酒吧找格斯买咖啡或沙拉",
]
FESTIVAL_ESC = [
    "参加今天的节日，现场要选活动或买限定商品",
    "节日上想邀请人跳舞，但好感还不够",
    "节日摊位想买限定品，钱可能不够",
    "节日的比赛/展览还没准备好",
    "节日结束前想再逛一圈",
]

SUBTASK_DESC_BY_KEY: Dict[tuple, str] = {
    ("npc", "interact"): "只写找村民聊天、送礼、问日程的句子，不要写电视/机器/购物",
    ("machine", "interact"): "只写操作酿酒桶/熔炉/蛋黄酱机/蜂房/木桶等机器的句子",
    ("tv", "interact"): "只写打开电视看天气预报/运势/节目的句子",
    ("shop", "interact"): "只写去商店买种子/工具/鱼饵/饲料/木材/食物或去皮埃尔店升级背包的句子，自然带出商品或商店",
    ("festival", "none"): "只写参加节日、节日现场选活动/买限定品的句子",
    ("pet", "pet_animal"): "只写摸猫/狗/马/兔子等宠物的句子",
    ("animal", "pet_animal"): "只写照料农场鸡/牛/羊/猪等动物的句子",
}

SUBTASKS: List[Dict[str, Any]] = [
    {"kind": "tree", "primitive": "chop_tree", "quota": 2400},
    {"kind": "tree", "primitive": "use_tool", "quota": 320},
    {"kind": "rock", "primitive": "mine_rock", "quota": 1800},
    {"kind": "mine", "primitive": "enter_mine", "quota": 900},
    {"kind": "mine", "primitive": "descend_mine", "quota": 800},
    {"kind": "debris", "primitive": "clear_area", "quota": 1900},
    {"kind": "exploration", "primitive": "explore", "quota": 1500},
    {"kind": "forage", "primitive": "collect_forage", "quota": 1100},
    {"kind": "water_shore", "primitive": "fish", "quota": 2600},
    {"kind": "water_source", "primitive": "refill_can", "quota": 2000},
    {"kind": "crop", "primitive": "harvest", "quota": 1100},
    {"kind": "crop", "primitive": "water_crops", "quota": 1100},
    {"kind": "crop", "primitive": "plant_seeds", "quota": 900},
    {"kind": "crop", "primitive": "till_area", "quota": 900},
    {"kind": "pet", "primitive": "pet_animal", "quota": 1800},
    {"kind": "animal", "primitive": "pet_animal", "quota": 1100},
    {"kind": "npc", "primitive": "interact", "quota": 2400},
    {"kind": "machine", "primitive": "interact", "quota": 800},
    {"kind": "tv", "primitive": "interact", "quota": 700},
    {"kind": "shipping_bin", "primitive": "ship_items", "quota": 2200},
    {"kind": "chest", "primitive": "store_items", "quota": 1600},
    {"kind": "chest", "primitive": "tidy_backpack", "quota": 1100},
    {"kind": "home", "primitive": "sleep", "quota": 2100},
    {"kind": "shop", "primitive": "interact", "quota": 1800},
    {"kind": "festival", "primitive": "none", "quota": 1300},
]

PRIMITIVE_FAMILY: Dict[str, str] = {
    "chop_tree": "chop_tree", "use_tool": "clear_area", "mine_rock": "mine_rock",
    "enter_mine": "mine_rock", "descend_mine": "mine_rock", "clear_area": "clear_area",
    "explore": "explore", "collect_forage": "explore", "fish": "fish", "refill_can": "refill_can",
    "harvest": "crop_work", "water_crops": "crop_work", "plant_seeds": "crop_work", "till_area": "crop_work",
    "pet_animal": "pet_animal", "interact": "npc_interact", "ship_items": "ship_items",
    "store_items": "store_items", "tidy_backpack": "store_items", "sleep": "home_and_escalate",
    "none": "home_and_escalate",
}

PRIMITIVE_KIND: Dict[str, str] = {
    "chop_tree": "tree", "use_tool": "tree", "mine_rock": "rock", "enter_mine": "mine",
    "descend_mine": "mine", "clear_area": "debris", "explore": "exploration",
    "collect_forage": "forage", "fish": "water_shore", "refill_can": "water_source",
    "harvest": "crop", "water_crops": "crop", "plant_seeds": "crop", "till_area": "crop",
    "pet_animal": "pet", "interact": "npc", "ship_items": "shipping_bin",
    "store_items": "chest", "tidy_backpack": "chest", "sleep": "home",
    "none": "shop",
}

# 每个原语的额外情境倾向（给强师更具体的场景约束）
PRIMITIVE_SCENARIO_HINT: Dict[str, List[str]] = {
    "enter_mine": ["矿洞入口", "下矿", "骷髅矿洞"],
    "descend_mine": ["下到更深层", "找楼梯", "坐电梯"],
    "plant_seeds": ["播种", "种下", "种子"],
    "till_area": ["翻地", "开垦", "锄头", "刨地"],
    "water_crops": ["浇水", "旱", "缺水"],
    "harvest": ["收", "摘", "成熟", "割"],
    "use_tool": ["树桩", "原木", "挡路", "砍不动"],
    "tidy_backpack": ["整理", "归拢", "腾格子", "塞箱子"],
    "interact": ["电视", "酿酒桶", "机器", "聊天", "送礼"],
    "none": ["买种子", "节日", "剧情", "任务"],
}

STYLES = [
    "极简（2~6 字，省略主语）", "标准口语（10~20 字）", "啰嗦带理由（20~40 字）",
    "方言/网络口语", "犹豫不确定", "催促", "礼貌请求", "自言自语",
    "带数量或时长", "间接表达（只说需求）", "带天气/时间背景", "儿童/老人语气",
    "玩笑调侃", "带错别字或缩写", "重复补充",
]
CONTEXTS = ["早上体力满", "下午三点", "天快黑", "下雨", "背包快满", "背包很空",
            "刚下矿", "心情很好", "没钱了", "刚升级工具", "刚过完节日", "明天有雨"]

# 天气/地图从情境文本推断，构建器据此绑定世界状态
MAP_WORDS = [
    ("皮埃尔", "SeedShop"), ("杂货店", "SeedShop"), ("种子店", "SeedShop"), ("背包", "SeedShop"),
    ("铁匠", "Blacksmith"), ("克林特", "Blacksmith"),
    ("鱼店", "FishShop"), ("威利", "FishShop"),
    ("牧场", "AnimalShop"), ("玛妮", "AnimalShop"),
    ("木匠", "ScienceHouse"), ("罗宾", "ScienceHouse"),
    ("酒吧", "Saloon"), ("格斯", "Saloon"),
    ("诊所", "Hospital"), ("哈维", "Hospital"),
    ("探险家公会", "AdventureGuild"),
    ("煤矿森林", "Forest"), ("秘密森林", "Forest"), ("森林", "Forest"),
    ("沙滩", "Beach"), ("海边", "Beach"), ("农场", "Farm"), ("温室", "Greenhouse"),
    ("镇上", "Town"), ("鹈鹕镇", "Town"), ("沙漠", "Desert"), ("山上", "Mountain"),
    ("矿洞", "Mine"), ("骷髅矿洞", "SkullCave"), ("姜岛", "IslandSouth"), ("火车站", "Railroad"),
    ("巴士站", "BusStop"),
]


def infer_weather(text: str) -> Optional[str]:
    if any(k in text for k in ("雨天", "下雨", "绿雨", "淋雨")):
        return "rain"
    if any(k in text for k in ("晴天", "太阳", "大晴")):
        return "sun"
    return None


def infer_map(text: str, kind: str = "") -> Optional[str]:
    if kind in ("chest", "shipping_bin", "home", "tv", "festival", "machine", "npc"):
        return None
    for word, map_name in MAP_WORDS:
        if kind != "shop" and map_name in ("SeedShop", "Blacksmith", "FishShop", "AnimalShop", "ScienceHouse", "Saloon", "Hospital", "AdventureGuild"):
            continue
        if word in text:
            return map_name
    return None


PROMPT = """你是星露谷中文语料采集员。请生成 {count} 条**互不相同**的玩家口语意图，都指向同一操作：{desc}。
本轮情境：{situation}
硬约束：
1. 只写玩家对助手说的话，不写解释、不编号；
2. 2~45 个汉字，允许省略主语、语气词、口癖、错别字；
3. 必须能判断出是「{desc}」，不能写成别的动作（尤其分清：浇水≠收菜，灌水壶≠钓鱼，砍树≠清杂草）；
4. 至少一半句子自然带出情境里的对象（作物/鱼/村民/节日/矿层/任务名），但不要照抄情境；
5. 句式多样：{style}；状态参考：{context}；
6. 禁止彼此只差一两个字。
只输出 JSON：{{"intents": ["..."]}}"""

VERIFY = """你是星露谷意图质检员。目标操作：{desc}。
下面每句玩家口语，如果清晰指向该操作（允许自然间接表达）保留，否则剔除（例如把浇水说成收菜、把灌水说成钓鱼）。
输入：{items}
只输出 JSON：{{"keep_indices": [0, 2, ...]}}"""


def chat(cfg: Dict[str, str], prompt: str, retries: int = 5, temperature: float = 0.95) -> str:
    payload = {
        "model": cfg["model"], "temperature": temperature, "max_tokens": 1600,
        "response_format": {"type": "json_object"},
        "chat_template_kwargs": {"enable_thinking": False},
        "messages": [{"role": "user", "content": prompt}],
    }
    headers = {"Content-Type": "application/json"}
    if cfg.get("api_key"):
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    req = urllib.request.Request(f"{cfg['base_url'].rstrip('/')}/chat/completions",
                                 data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 headers=headers, method="POST")
    last: Optional[Exception] = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            content = body["choices"][0]["message"]["content"]
            if not str(content or "").strip():
                raise RuntimeError("强师返回空 content")
            return content
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(3.0 * (attempt + 1))
    raise RuntimeError(f"强师调用失败: {last}")


def parse_texts(raw: str) -> List[str]:
    data = json.loads(raw)
    arr = data.get("intents")
    if not isinstance(arr, list):
        raise RuntimeError(f"强师输出缺少 intents: {raw[:160]}")
    out = []
    for item in arr:
        text = str(item).strip().strip('"').strip("'")
        if not (2 <= len(text) <= 50):
            continue
        if not re.search(r"[\u4e00-\u9fff]", text):
            continue
        if any(bad in text for bad in ("维基", "攻略", "模组", "SVE", "里奇赛德")):
            continue
        out.append(text)
    return out


def keep_indices(raw: str, n: int) -> List[int]:
    data = json.loads(raw)
    arr = data.get("keep_indices")
    if not isinstance(arr, list):
        raise RuntimeError(f"质检输出缺少 keep_indices: {raw[:160]}")
    out = []
    for x in arr:
        try:
            i = int(x)
        except (TypeError, ValueError):
            continue
        if 0 <= i < n:
            out.append(i)
    return out


def gen_subtask(args, cfg, kind: str, primitive: str, scenarios: List[Dict[str, Any]],
                target: int, seed: int, _depth: int = 0) -> Dict[str, Any]:
    import hashlib
    import random

    rng = random.Random(seed)
    desc = SUBTASK_DESC_BY_KEY.get((kind, primitive), SUBTASK_DESC[primitive])
    fam = PRIMITIVE_FAMILY[primitive]
    key = f"{kind}__{primitive}"
    if kind == "shop":
        pool = [s for s in scenarios if s.get("tag") == "商店"]
        pool += [{"family": fam, "situation": s, "tag": "商店"} for s in SHOP_ESC]
    elif primitive == "none":
        pool = [s for s in scenarios if s.get("tag") == "节日" and s["family"] == "npc_interact"]
        pool += [{"family": fam, "situation": s, "tag": "升级"} for s in FESTIVAL_ESC]
    elif kind == "pet":
        pool = [s for s in scenarios if s.get("tag") == "宠物"]
    elif kind == "animal":
        pool = [s for s in scenarios if s.get("tag") == "动物" and s["family"] == "pet_animal"]
    else:
        base = [s for s in scenarios if s["family"] == fam and s.get("tag") != "升级"]
        if kind == "npc":
            base = [s for s in base if s.get("tag") in ("好感", "日程", "闲聊", "村民")]
        if kind == "crop" and primitive in ("harvest", "water_crops"):
            base = [s for s in base if s.get("tag") not in ("播种", "翻地")]
        if kind == "exploration":
            base = [s for s in base if s.get("tag") != "采集"]
        if kind == "chest" and primitive == "store_items":
            base = [s for s in base if s.get("tag") not in ("任务", "整理")]
        if kind == "machine":
            base = [s for s in scenarios if s.get("tag") == "机器"] or base
        elif kind == "tv":
            base = [s for s in scenarios if s.get("tag") == "电视"] or base
        elif kind == "forage":
            base = [s for s in scenarios if s.get("tag") == "采集"] or base
        elif primitive == "plant_seeds":
            base = [s for s in scenarios if s.get("tag") == "播种"] or base
        elif primitive == "till_area":
            base = [s for s in scenarios if s.get("tag") == "翻地"] or base
        elif primitive == "use_tool":
            base = [s for s in scenarios if s.get("tag") == "树桩"] or base
        elif primitive == "tidy_backpack":
            base = [s for s in scenarios if s.get("tag") == "整理"] or base
        hints = PRIMITIVE_SCENARIO_HINT.get(primitive, [])
        pref = [s for s in base if any(h in s["situation"] for h in hints)]
        rest = [s for s in base if s not in pref]
        pool = pref + rest
    if not pool:
        raise RuntimeError(f"{key} 没有可用情境")
    path = args.out_dir / f"{key}.jsonl"
    seen: set = set()
    rows: List[Dict[str, Any]] = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                seen.add(rec["text"])
                rows.append(rec)
    need = max(0, target - len(seen))
    if need == 0:
        print(f"[v31-intents] {primitive} 已有 {len(seen)} 条")
        return {"primitive": primitive, "count": len(seen)}

    tasks = []
    for i in range(0, need, args.count):
        scen = pool[(len(tasks) + len(seen)) % len(pool)]
        prompt = PROMPT.format(count=min(args.count, need - i), desc=desc,
                               situation=scen["situation"],
                               style=STYLES[(len(tasks) + len(seen)) % len(STYLES)],
                               context=CONTEXTS[(len(tasks) + len(seen)) % len(CONTEXTS)])
        tasks.append((prompt, scen))
    started = time.time()
    lock = threading.Lock()
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(chat, cfg, p): sc for p, sc in tasks}
        for idx, fut in enumerate(concurrent.futures.as_completed(futures)):
            scen = futures[fut]
            raw = fut.result()
            texts = parse_texts(raw)
            keep = list(range(len(texts)))
            if args.verify and texts:
                keep = []
                for attempt in range(2):
                    try:
                        vraw = chat(cfg, VERIFY.format(desc=desc, items=json.dumps(texts, ensure_ascii=False)),
                                    temperature=0.0)
                        keep = keep_indices(vraw, len(texts))
                        break
                    except Exception as exc:  # noqa: BLE001
                        if attempt == 1:
                            raise RuntimeError(f"{primitive} 强师质检连续失败，拒绝静默放行: {exc}") from exc
            with lock:
                for i in keep:
                    text = texts[i]
                    if text in seen:
                        continue
                    seen.add(text)
                    rows.append({
                        "text": text, "primitive": primitive, "kind": kind, "family": fam,
                        "scenario_id": hashlib.md5(scen["situation"].encode("utf-8")).hexdigest()[:10],
                        "required_weather": infer_weather(scen["situation"]),
                        "required_map": infer_map(scen["situation"], kind),
                        "requires_escalation": primitive == "none",
                    })
                path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                                encoding="utf-8")
            if (idx + 1) % 10 == 0:
                print(f"[v31-intents] {key} {len(rows)}/{target} "
                      f"({time.time() - started:.0f}s)", flush=True)
    print(f"[v31-intents] {key} 完成 {len(rows)} 条", flush=True)
    if len(rows) < target:
        if _depth >= 3:
            raise RuntimeError(f"{key} 连续 4 轮仍只生成 {len(rows)}/{target} 条，"
                               "拒绝以不足配额进入数据集构建")
        print(f"[v31-intents] {key} 不足 {target}，继续补 {target - len(rows)} 条", flush=True)
        return gen_subtask(args, cfg, kind, primitive, scenarios, target, seed + 7919, _depth + 1)
    return {"key": key, "count": len(rows)}


def main() -> int:
    parser = argparse.ArgumentParser(description="WT v3.1 子原语意图语料")
    parser.add_argument("--base-url", default=os.environ.get("WT_TEACHER_URL", "http://127.0.0.1:8000/v1"))
    parser.add_argument("--model", default=os.environ.get("WT_TEACHER_MODEL", "Qwen/Qwen3-30B-A3B"))
    parser.add_argument("--api-key", default=os.environ.get("WT_TEACHER_KEY", ""))
    parser.add_argument("--primitives", nargs="*", default=None)
    parser.add_argument("--per-primitive", type=int, default=0, help="0 表示按配额 1.15 倍自动取")
    parser.add_argument("--count", type=int, default=40)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--verify", action="store_true", default=True)
    parser.add_argument("--no-verify", dest="verify", action="store_false")
    parser.add_argument("--out-dir", type=Path, default=PLUGIN_ROOT / "datasets" / "wt_v31_intents")
    parser.add_argument("--wiki-dir", default=os.environ.get("WT_WIKI_DIR", ""))
    parser.add_argument("--facts", default=os.environ.get(
        "WT_FACTS", str(PLUGIN_ROOT / "datasets" / "wt_v3_facts.json")))
    args = parser.parse_args()
    cfg = {"base_url": args.base_url, "model": args.model, "api_key": args.api_key}
    args.out_dir.mkdir(parents=True, exist_ok=True)
    scenarios = build_scenarios(args.wiki_dir or None, args.facts or None)

    subtasks = [s for s in SUBTASKS if not args.primitives or s["primitive"] in args.primitives]
    for idx, sub in enumerate(subtasks):
        target = args.per_primitive or int(sub["quota"] * 1.25)
        gen_subtask(args, cfg, sub["kind"], sub["primitive"], scenarios, target, 20261208 + idx)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
