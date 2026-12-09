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


def build_scenarios(wiki_dir: str | None = None, facts_path: str | None = None) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []

    def add(family: str, situation: str, tag: str) -> None:
        out.append({"family": family, "situation": situation, "tag": tag})

    for season, crops in CROPS.items():
        for crop in crops:
            add("crop_work", f"{season}天，地里种着{crop}，要看成熟/浇水/补种", "作物")
            add("ship_items", f"收了一波{crop}，背包快满了想卖钱", "出货")
            add("clear_area", f"准备在{season}开新地种{crop}，先清理杂草树枝", "开地")

    for name, detail in FESTIVALS:
        add("npc_interact", f"{name}：{detail}，现场要选活动/买限定商品", "节日")
        add("ship_items", f"{name}之前把囤的作物卖掉换钱", "出货")

    for quest, detail in QUESTS:
        add("npc_interact", f"任务「{quest}」：{detail}", "任务")
        add("store_items", f"任务「{quest}」需要的东西还没凑齐，想先整理材料", "任务")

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
        add("mine_rock", f"想升级到{tier}，需要攒矿石和钱", "工具升级")
        add("chop_tree", f"升级{tier}之前先囤木材和硬木", "工具升级")

    for npc in ["潘妮", "阿比盖尔", "莉亚", "玛鲁", "海莉", "艾米丽", "山姆", "塞巴斯蒂安",
                "亚历克斯", "艾利欧特", "哈维", "谢恩", "贾斯", "文森特", "克林特",
                "罗宾", "玛妮", "威利", "格斯", "卡洛琳", "乔迪", "皮埃尔", "艾芙琳", "乔治"]:
        add("npc_interact", f"想和{npc}提升好感，准备送ta喜欢的东西", "好感")
        add("npc_interact", f"听说{npc}今天在镇上，想去找ta聊两句", "日程")
        add("npc_interact", f"好久没见{npc}，想过去打个招呼", "闲聊")

    for animal in ["鸡", "牛", "羊", "猪", "兔子", "马"]:
        add("pet_animal", f"农场里的{animal}今天还没照料，想过去看看摸摸", "动物")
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

    for place in ["农场池塘", "河边", "海边", "水井", "温室水槽", "山顶湖", "森林池塘",
                  "沙漠绿洲", "秘密森林池塘", "矿洞水池", "岛屿河边", "农场水槽"]:
        add("refill_can", f"水壶空了，去{place}灌满再回来浇地", "浇水")
        add("refill_can", f"浇到一半没水了，得去{place}补水", "浇水")
    for pet in ["猫", "狗", "马", "兔子"]:
        add("pet_animal", f"{pet}今天还没摸，想过去看看它", "宠物")
        add("pet_animal", f"外面下雨，想看看{pet}是不是在屋里", "宠物")
        add("pet_animal", f"想给{pet}刷刷毛/喂点东西再摸一摸", "宠物")
    for tree in ["橡树", "枫树", "松树", "桃花心木", "大树桩"]:
        add("chop_tree", f"想砍{tree}拿木材/硬木", "木材")
        add("chop_tree", f"农场里的{tree}挡路了，想砍掉", "木材")
    for place in ["镇上", "海边", "森林", "山上", "沙漠", "秘密森林", "矿洞入口", "巴士站",
                  "铁路", "温泉", "社区中心", "博物馆", "鱼店", "酒吧", "Joja 超市",
                  "电影院", "岛屿", "农场后山", "煤矿森林深处", "女巫沼泽"]:
        add("explore", f"想去{place}转一圈看看有什么", "探索")
    for time_text in ["天快黑了", "刚下矿回来", "干完农活", "过完节", "凌晨一点"]:
        add("home_and_escalate", f"{time_text}，想回家休息/睡觉", "作息")

    for shop, items in [("皮埃尔种子店", "当季种子/肥料"), ("铁匠铺", "升级工具/买矿石"),
                        ("玛妮牧场", "买鸡/牛/饲料"), ("鱼店", "买鱼饵/鱼竿"),
                        ("木匠店", "买木材/建鸡舍")]:
        add("npc_interact", f"去{shop}想买{items}，先看看钱够不够", "商店")

    for machine in ["酿酒桶", "熔炉", "蛋黄酱机", "奶酪机", "蜂房", "木桶", "种子制造机",
                    "压酪机", "织布机", "小桶", "回收机", "罐头瓶"]:
        add("npc_interact", f"{machine}该收产物了/要放料，想过去操作一下", "机器")
    for show in ["天气预报", "运势", "电视节目", "每日运势", "天气预警", "烹饪节目", "重播",
                 "幸运值", "明天的天气", "钓鱼节目"]:
        add("npc_interact", f"想打开电视看{show}", "电视")
    for item in ["野山葵", "黄水仙", "韭葱", "蒲公英", "贝壳", "珊瑚", "蘑菇", "黑莓",
                 "榛子", "冬根", "水晶果", "雪山药"]:
        add("explore", f"路边看到{item}，想顺手捡起来", "采集")
    for crop in ["防风草", "土豆", "花椰菜", "蓝莓", "南瓜", "草莓", "玉米", "小麦", "甜瓜", "杨桃"]:
        add("crop_work", f"把{crop}种子播到翻好的地里", "播种")
    for area in ["新开的地", "温室", "农场南边", "屋前空地", "鸡舍旁", "矿洞出口的空地",
                 "河边空地", "森林边的地", "大棚里", "山坡上"]:
        add("crop_work", f"用锄头把{area}翻一遍准备种东西", "翻地")
    for obj in ["树桩", "原木", "挡路的枯树", "倒下的树干", "农场角落的树桩",
                "森林里的枯木", "被雷劈倒的树", "路边横着的木头", "大树桩", "小树苗挡路"]:
        add("clear_area", f"{obj}挡路，想用工具敲开/挪走", "树桩")
    for bag in ["背包塞满了", "包里材料乱", "矿石化石混在一起", "种子和食物占格子",
                "钓的鱼没地方放", "采的花草堆在背包", "木头石头混一起", "礼物和作物挤满",
                "矿洞战利品太多", "背包只剩一格", "刚钓的鱼太占地方", "背包被种子塞满"]:
        add("store_items", f"{bag}，想整理一下放进箱子", "整理")

    for m in ["小桶", "大桶", "罐头瓶", "压酪机", "织布机", "熔炉", "蜂房", "种子机",
              "回收机", "史莱姆压榨机", "木桶", "蛋黄酱机", "奶酪机"]:
        add("npc_interact", f"{m}里还有东西没收，想过去看看", "机器")
    for s in ["天气预报", "明日天气", "每日运势", "幸运值", "烹饪节目", "钓鱼节目",
              "重播节目", "电视购物", "天气预警", "节日预告"]:
        add("npc_interact", f"打开电视看{s}", "电视")
    for area in ["温室左边", "温室右边", "农场北边", "农场东边", "农场西边", "河边新地",
                 "屋后空地", "鸡舍外", "谷仓旁", "秘密森林边", "矿洞入口旁", "农场正门",
                 "池塘边", "小屋后面", "南边荒地"]:
        add("crop_work", f"把{area}的土翻一遍", "翻地")
    for seed in ["草莓种子", "蓝莓种子", "南瓜种子", "玉米种子", "小麦种子", "甜瓜种子",
                 "杨桃种子", "花椰菜种子", "土豆种子", "防风草种子", "辣椒种子", "茄子种子",
                 "菠菜种子", "葡萄种子", "啤酒花种子"]:
        add("crop_work", f"把{seed}播到已经翻好的地里", "播种")
    for obj in ["粗树桩", "大原木", "枯树", "倒木", "雷劈树", "硬木树桩", "路中间的木桩",
                "农场边上的老树", "挡门的树干", "河边倒树"]:
        add("clear_area", f"{obj}挡路，想用斧头处理掉", "树桩")
    for shop, goods in [("皮埃尔", "防风草种子"), ("皮埃尔", "蓝莓种子"), ("皮埃尔", "肥料"),
                        ("罗宾", "木材"), ("罗宾", "石头"), ("克林特", "铜矿石"),
                        ("玛妮", "干草"), ("威利", "鱼饵"), ("格斯", "咖啡"),
                        ("哈维", "能量滋补水")]:
        add("npc_interact", f"去{shop}那里买{goods}", "商店")
    for bp in ["升级24格大背包", "把背包扩容到36格", "去皮埃尔店买大背包", "背包太小想去扩容",
               "攒够钱去皮埃尔柜台升级背包", "去杂货店升级背包格数"]:
        add("npc_interact", f"{bp}，方便下矿和种地", "商店")
    for animal in ["小鸡", "小牛", "小羊", "小猪", "小兔", "小鸭", "山羊", "绵羊",
                   "鸵鸟", "恐龙", "奶牛", "公鸡", "母鸡"]:
        add("pet_animal", f"去看看农场里的{animal}，顺便摸摸", "动物")
    for it in ["野蒜", "蒲公英", "榛子", "冬根", "水晶果", "雪山药", "鸡油菌", "红蘑菇",
               "紫蘑菇", "鹦鹉螺", "海胆", "珊瑚", "贝壳"]:
        add("explore", f"在附近找{it}，想捡回去", "采集")

    for bag in ["箱子里东西太乱", "矿石和宝石攒了一堆", "想把矿和种子分开放", "想把鱼和作物分开",
                "收了一批木材石头", "想把收藏品存好", "想把礼物单独存起来", "工具材料要分类保存",
                "把多余作物放进箱子", "把农副产品存进箱子", "想把矿石存起来", "钓具和鱼饵先存着"]:
        add("store_items", f"{bag}，分类存进箱子保存", "存储")
    for t in ["凌晨一点", "已经很晚了", "体力耗尽", "明天要早起", "外面下雨了", "干完活了",
              "天黑了", "想早点睡", "明天有节日", "累了"]:
        add("home_and_escalate", f"{t}，想回家睡觉", "作息")

    for bag in ["背包里全是鱼", "包里堆满矿石", "木头占了半包", "种子快把包塞爆",
                "战利品没地方放", "礼物盒占格子", "钓具和鱼混在一起", "采的果子太多",
                "背包只剩两格", "工具以外的杂物太多", "矿洞出来背包爆满", "作物收太多拿不下"]:
        add("store_items", f"{bag}，想整理一下放进箱子", "整理")
    for pet in ["小猫", "大狗", "马", "兔子", "乌龟", "猫", "狗"]:
        add("pet_animal", f"{pet}在农场里，想过去摸一摸", "宠物")
        add("pet_animal", f"今天还没理{pet}，想看看它", "宠物")
    for shop, goods in [("皮埃尔", "花椰菜种子"), ("皮埃尔", "土豆种子"), ("罗宾", "硬木"),
                        ("克林特", "铁矿石"), ("玛妮", "鸡"), ("玛妮", "牛"),
                        ("威利", "蟹笼"), ("格斯", "沙拉"), ("哈维", "药"),
                        ("皮埃尔", "背包升级"), ("罗宾", "谷仓"), ("罗宾", "鸡舍"),
                        ("克林特", "工具升级"), ("威利", "鱼竿"), ("玛妮", "饲料")]:
        add("npc_interact", f"去{shop}那里买{goods}", "商店")
    for s in ["早间新闻", "天气频道", "运势频道", "烹饪教学", "钓鱼教学", "重播",
              "节日特别节目", "农场教学", "矿洞安全", "天气预报重播"]:
        add("npc_interact", f"打开电视看{s}", "电视")
    for obj in ["半截树桩", "路边枯木", "大木头", "倒下的小树", "农场里的老树桩",
                "森林的倒木", "挡路树干", "砍过的树桩", "河边的枯树", "山坡上的原木"]:
        add("clear_area", f"{obj}想用工具清掉", "树桩")
    for animal in ["鸡", "牛", "羊", "猪", "兔子", "马", "鸭", "山羊", "绵羊", "鸵鸟", "恐龙", "奶牛"]:
        add("pet_animal", f"农场里的{animal}今天还没照料，想过去看看摸摸", "动物")
    for pet in ["猫", "狗", "马", "兔子", "乌龟"]:
        add("pet_animal", f"{pet}今天还没摸，想过去看看它", "宠物")

    if facts_path:
        import json
        from pathlib import Path

        p = Path(facts_path)
        if p.exists():
            facts = json.loads(p.read_text(encoding="utf-8"))
            for f in facts.get("fish", [])[:80]:
                seasons = str(f.get("seasons") or "")
                weather = str(f.get("weather") or "")
                season_cn = {"spring": "春", "summer": "夏", "fall": "秋", "winter": "冬"}
                s_cn = "".join(season_cn.get(s, "") for s in seasons.split()) or "当季"
                w_cn = "晴天" if weather == "sunny" else ("雨天" if weather == "rainy" else "不限天气")
                add("fish", f"{s_cn}天{w_cn}去水边钓鱼，想蹲到好鱼", "事实")
            for c in facts.get("crops", [])[:50]:
                seasons = "/".join(str(s) for s in (c.get("seasons") or [])) or "当季"
                add("crop_work", f"{seasons}种作物，要浇水/收获", "事实")
            for m in facts.get("monsters", [])[:40]:
                add("mine_rock", "下矿遇到怪物，想先敲矿石/清怪再走", "事实")

    if wiki_dir:
        import json
        from pathlib import Path

        path = Path(wiki_dir) / "pages.jsonl"
        titles_file = Path(__file__).resolve().parent / "wiki_core_titles.txt"
        allowed = set()
        if titles_file.exists():
            allowed = {line.strip() for line in titles_file.read_text(encoding="utf-8").splitlines() if line.strip()}
        if path.exists() and allowed:
            keyword_family = [
                ("节日", "npc_interact"), ("宴会", "npc_interact"), ("夜市", "npc_interact"),
                ("任务", "npc_interact"), ("委托", "npc_interact"), ("好感", "npc_interact"),
                ("结婚", "npc_interact"), ("村民", "npc_interact"),
                ("鱼", "fish"), ("作物", "crop_work"), ("种子", "crop_work"), ("耕种", "crop_work"),
                ("矿", "mine_rock"), ("怪物", "mine_rock"),
                ("建筑", "store_items"), ("工具", "store_items"), ("机器", "store_items"),
                ("动物", "pet_animal"), ("宠物", "pet_animal"),
            ]
            for line in path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                title = str(row.get("title") or "")
                if title not in allowed:
                    continue
                text = " ".join(str(row.get("text") or "").split())
                if len(text) < 60:
                    continue
                fam = next((f for k, f in keyword_family if k in title), "")
                if not fam:
                    continue
                add(fam, f"{title}：{text[:140]}", "wiki")
    seen = set()
    dedup = []
    for row in out:
        key = (row["family"], row["tag"], row["situation"])
        if key in seen:
            continue
        seen.add(key)
        dedup.append(row)
    return dedup


if __name__ == "__main__":
    items = build_scenarios()
    print(len(items))
    for it in items[:10]:
        print(it)
