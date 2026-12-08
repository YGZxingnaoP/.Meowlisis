#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用真实 LLM 批量生成 WT v3 训练用自然口语意图语料（按 12 动作族分文件，可续跑）。

模板槽位组合出来的句子句式单一，撑不起"成千上万种自然表述"。本工具调用仓库
config.yml 里已配置的 chat 模型（默认阿里云 qwen-plus），按动作族 × 风格 × 场景批量
生成中文口语意图，严格校验/去重后落盘，供 build_wt_v3_dataset.py 直接消费。

用法：
    python scripts/tools/gen_wt_v3_intents.py --per-family 3000 --workers 8
    python scripts/tools/gen_wt_v3_intents.py --families chop_tree fish --per-family 200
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
OUT_DEFAULT = PLUGIN_ROOT / "datasets" / "wt_v3_intents"

sys.path.insert(0, str(PLUGIN_ROOT))
from agent.grounding.wt_taxonomy import ACTION_FAMILIES  # noqa: E402
from wt_scenario_catalog import build_scenarios  # noqa: E402

FAMILY_DESC: Dict[str, str] = {
    "chop_tree": "用斧头砍树收集木材",
    "mine_rock": "用十字镐敲石头/挖矿",
    "clear_area": "清理杂草、树枝、碎石等杂物",
    "explore": "单纯闲逛、散步、看看风景（不做任何破坏）",
    "fish": "拿鱼竿钓鱼",
    "crop_work": "收作物、浇水、播种、翻地",
    "refill_can": "给水壶/喷壶灌水（不是钓鱼）",
    "pet_animal": "找到并抚摸宠物/动物",
    "npc_interact": "找某个村民说话/送东西",
    "ship_items": "把东西放到农场的发货箱卖掉",
    "store_items": "把东西存进箱子、整理背包",
    "home_and_escalate": "回家睡觉/休息",
}

FAMILY_KEYWORDS: Dict[str, List[str]] = {
    "chop_tree": ["砍", "树", "木头", "木材", "伐", "劈", "斧"],
    "mine_rock": ["敲", "石头", "矿", "镐", "砸", "煤", "石"],
    "clear_area": ["清", "草", "枯枝", "杂物", "收拾", "割", "除"],
    "explore": ["逛", "走", "转", "溜达", "散步", "看看", "透气"],
    "fish": ["钓", "竿", "鱼"],
    "crop_work": ["收", "浇", "种", "作物", "菜", "摘", "田", "松土"],
    "refill_can": ["水壶", "喷壶", "灌", "打水", "补水", "装水"],
    "pet_animal": ["摸", "猫", "狗", "宠物", "撸", "抱", "逗"],
    "npc_interact": ["找", "聊", "说", "打招呼", "送", "见", "拜访"],
    "ship_items": ["发货", "出货", "卖", "箱", "换钱", "清背包"],
    "store_items": ["存", "箱子", "整理", "背包", "收起来", "放"],
    "home_and_escalate": ["睡", "回家", "休息", "躺", "收工", "歇"],
}

STYLES = [
    "极简（2~5 个字，省略主语，像随口一说）",
    "标准口语（10~20 字，像对助手正常说话）",
    "啰嗦抱怨（20~40 字，带情绪、说理由）",
    "方言/网络口语（可以带点口音、口头禅、语气词）",
    "犹豫不确定（比如'要不要…''是不是该…'）",
    "命令/催促（'赶紧''快去'）",
    "礼貌请求（'能帮我…吗''麻烦你…'）",
    "自言自语（不是对助手说，像嘀咕）",
    "带具体数量或时长（'砍三棵''钓半小时'）",
    "间接表达（只说需求不说动作，比如'木头又不够了'）",
    "带背景条件（'天快黑了''背包满了''下雨了'）",
    "儿童/老人语气（天真或絮叨）",
    "玩笑/调侃语气",
    "带打字错误或口语缩写（如'去钓会鱼''砍下树'）",
    "重复啰嗦（一句话说两遍或补充说明）",
]

CONTEXTS = [
    "早上刚起床，体力满", "下午三点，太阳很大", "傍晚天快黑", "下雨天",
    "背包快满了", "背包很空", "刚下过矿很累", "今天心情很好", "有点烦躁",
    "刚收完一波作物", "身上没钱了", "刚升级完工具", "刚过完节日", "明天有雨天预报",
]

NPC_NAMES = list(dict.fromkeys([
    "潘妮", "皮埃尔", "罗宾", "艾米丽", "阿比盖尔", "塞巴斯蒂安", "山姆", "海莉",
    "艾利欧特", "莉亚", "哈维", "克林特", "威利", "格斯", "玛妮", "卡洛琳",
    "乔迪", "德米特里厄斯", "莱纳斯", "帕姆", "谢恩", "贾斯", "文森特", "艾芙琳",
    "乔治", "刘易斯", "玛鲁", "肯特", "桑迪", "科罗布斯", "矮人", "雷欧",
    "法师", "冈瑟", "马龙", "吉尔", "莫里斯",
]))

PROMPT = """你是星露谷中文语料采集员。请生成 {count} 条**互不相同**的玩家口语意图，语义都必须指向：{desc}。
本轮具体情境：{situation}
硬约束：
1. 只生成"玩家对游戏助手说的话"，不要动作解释、不要编号；
2. 长度 2~45 个汉字，允许省略主语、语气词、口癖、错别字、网络用语；
3. 必须让人能判断出是「{desc}」，不要写成别的动作；
4. 至少一半句子要自然带出情境里的具体对象（作物/鱼/村民/节日/矿层/任务名等），但不要照抄情境说明；
5. 句式必须多样：{style}；参考状态：{context}；
6. 禁止彼此只差一两个字，禁止使用"去砍几棵树"这类通用句占多数。
示例（仅供风格参照）：{examples}
只输出 JSON：{{"intents": ["...", "..."]}}"""


def chat(cfg: Dict[str, str], prompt: str, retries: int = 4) -> str:
    payload = {
        "model": cfg["model"],
        "temperature": 0.95,
        "max_tokens": 2000,
        "response_format": {"type": "json_object"},
        "chat_template_kwargs": {"enable_thinking": False},
        "messages": [{"role": "user", "content": prompt}],
    }
    headers = {"Content-Type": "application/json"}
    if cfg.get("api_key"):
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    req = urllib.request.Request(
        f"{cfg['base_url'].rstrip('/')}/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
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
            time.sleep(2.0 * (attempt + 1))
    raise RuntimeError(f"强师调用失败: {last}")


def parse_intents(raw: str, family: str) -> List[str]:
    data = json.loads(raw)
    arr = data.get("intents")
    if not isinstance(arr, list):
        raise RuntimeError(f"LLM 返回缺少 intents 数组: {raw[:200]}")
    out = []
    for item in arr:
        text = str(item).strip().strip('"')
        if not (2 <= len(text) <= 60):
            continue
        if not re.search(r"[\u4e00-\u9fff]", text):
            continue
        if not any(k in text for k in FAMILY_KEYWORDS[family]):
            continue
        out.append(text)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="用云端本地强师生成 WT v3 意图语料")
    parser.add_argument("--base-url", default=os.environ.get("WT_TEACHER_URL", "http://127.0.0.1:8000/v1"))
    parser.add_argument("--model", default=os.environ.get("WT_TEACHER_MODEL", "Qwen/Qwen3-30B-A3B"))
    parser.add_argument("--api-key", default=os.environ.get("WT_TEACHER_KEY", ""))
    parser.add_argument("--families", nargs="*", default=None)
    parser.add_argument("--per-family", type=int, default=3000)
    parser.add_argument("--count", type=int, default=40)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--out-dir", type=Path, default=OUT_DEFAULT)
    parser.add_argument("--npcs-from", default="", help="真实 real_world 目录；提供后用其中 39 个真实村民名")
    args = parser.parse_args()

    npc_names = NPC_NAMES
    if args.npcs_from:
        from agent.perception.world_data import get_world_data
        world = get_world_data(args.npcs_from)
        npc_names = [str(n.get("name")) for n in world.npcs if n.get("name")]
        if not npc_names:
            raise RuntimeError(f"{args.npcs_from} 里没有 NPC 数据")

    cfg = {"base_url": args.base_url, "model": args.model, "api_key": args.api_key}
    scenarios: Dict[str, List[str]] = {}
    for item in build_scenarios():
        scenarios.setdefault(item["family"], []).append(item["situation"])
    for fam in scenarios:
        print(f"[intents] 情境目录 {fam}: {len(scenarios[fam])} 条", flush=True)
    families = args.families or list(ACTION_FAMILIES)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    seed_examples = {
        "chop_tree": "砍几棵树囤木头 / 木材又不够了 / 把后院那几棵砍了",
        "fish": "去河边钓会儿 / 甩两杆试试 / 想钓点鱼换钱",
        "npc_interact": "找潘妮聊聊天 / 去看看罗宾 / 好久没见艾米丽了",
    }
    lock = threading.Lock()
    for family in families:
        path = args.out_dir / f"{family}.jsonl"
        existing: List[str] = []
        if path.exists():
            existing = [json.loads(line)["text"] for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        seen = set(existing)
        need = max(0, args.per_family - len(seen))
        if need == 0:
            print(f"[intents] {family} 已有 {len(seen)} 条，跳过")
            continue
        tasks = []
        for i in range(0, need, args.count):
            style = STYLES[(len(tasks) + len(seen)) % len(STYLES)]
            context = CONTEXTS[(len(tasks) + len(seen)) % len(CONTEXTS)]
            count = min(args.count, need - i)
            fam_scenarios = scenarios.get(family) or [FAMILY_DESC[family]]
            situation = fam_scenarios[len(tasks) % len(fam_scenarios)]
            prompt = PROMPT.format(
                count=count, desc=FAMILY_DESC[family], style=style, context=context,
                situation=situation,
                examples=seed_examples.get(family, "随便说，别太长"),
            )
            if family == "npc_interact":
                prompt += f"\n本轮指定 NPC：{npc_names[len(tasks) % len(npc_names)]}，每条都要带这个人名。"
            tasks.append(prompt)

        started = time.time()
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futures = [pool.submit(chat, cfg, p) for p in tasks]
            for idx, fut in enumerate(concurrent.futures.as_completed(futures)):
                raw = fut.result()
                with lock:
                    new = 0
                    for text in parse_intents(raw, family):
                        if text in seen:
                            continue
                        seen.add(text)
                        existing.append(text)
                        new += 1
                    with path.open("w", encoding="utf-8") as f:
                        for text in existing:
                            f.write(json.dumps({"text": text}, ensure_ascii=False) + "\n")
                if (idx + 1) % 10 == 0:
                    print(f"[intents] {family} 批次 {idx + 1}/{len(tasks)} 累计 {len(seen)} 条 "
                          f"用时 {time.time() - started:.0f}s", flush=True)
        print(f"[intents] {family} 完成 {len(seen)} 条 -> {path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
