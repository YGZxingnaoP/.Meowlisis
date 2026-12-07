# -*- coding: utf-8 -*-
"""
GameKnowledgeGuard: 星露谷硬常识查表器与时间/体能硬守护（0 Token 成本）
避免主 LLM 犯低级游戏常识错：
1. 周三跑去吃皮埃尔杂货店的闭门羹，或晚上 18:00 后跑商店；
2. 找 NPC 时完全抓瞎，提供常见天气/时段位置线索；
3. 22:30 软提醒准备回家，23:30 触发 P0 强制自动回家睡觉（配合 WorldGraph 零 Token 接力回 FarmHouse）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple


# weekday: 1=Mon ... 7=Sun (星露谷中 day_of_month % 7: 1=Mon, 2=Tue, 3=Wed, 4=Thu, 5=Fri, 6=Sat, 0=Sun)
SHOP_HOURS: Dict[str, Dict[str, Any]] = {
    "SeedShop": {
        "name": "皮埃尔杂货店",
        "open": 900,
        "close": 1700,
        "closed_weekdays": {3},  # 周三公休！
    },
    "ScienceHouse": {
        "name": "罗宾木匠店",
        "open": 900,
        "close": 1700,
        "closed_weekdays": {2},  # 周二健身公休！
    },
    "Blacksmith": {
        "name": "克林特铁匠铺",
        "open": 900,
        "close": 1600,
        "closed_weekdays": set(),
    },
    "FishShop": {
        "name": "威利鱼店",
        "open": 900,
        "close": 1700,
        "closed_weekdays": {6},  # 周六经常外出钓鱼闭店
    },
    "AnimalShop": {
        "name": "玛妮牧场",
        "open": 900,
        "close": 1600,
        "closed_weekdays": {1, 2},  # 周一/周二不看店！
    },
    "Saloon": {
        "name": "星之果实餐吧",
        "open": 1200,
        "close": 2400,
        "closed_weekdays": set(),
    },
    "Museum": {
        "name": "博物馆",
        "open": 800,
        "close": 1800,
        "closed_weekdays": set(),
    },
}


NPC_SCHEDULE_HINTS: Dict[str, Dict[str, Tuple[str, str]]] = {
    "Penny": {
        "rain": ("Town", "雨天潘妮通常待在拖车屋或博物馆室内"),
        "morning": ("Town", "晴天上午潘妮常在小镇博物馆门口或广场大树下看书"),
        "afternoon": ("Town", "下午潘妮常带文森特和贾斯在镇广场/博物馆附近"),
    },
    "Robin": {
        "rain": ("ScienceHouse", "罗宾大多数时候都在山区木匠店柜台"),
        "morning": ("ScienceHouse", "罗宾上午通常在山区木匠店（周二除外，周二去杂货店健身）"),
        "afternoon": ("ScienceHouse", "罗宾下午在木匠店或山区门外"),
    },
    "Willy": {
        "rain": ("Beach", "威利通常在海滩鱼店里"),
        "morning": ("Beach", "清晨威利常在海滩栈道钓鱼，9:00 后回鱼店"),
        "afternoon": ("Beach", "下午威利一般在海滩鱼店柜台"),
    },
    "Marnie": {
        "rain": ("Forest", "玛妮大多在煤矿森林东侧的牧场屋里"),
        "morning": ("Forest", "周三至周日上午玛妮在煤矿森林牧场看店"),
        "afternoon": ("Forest", "下午玛妮在牧场或晚间去餐吧"),
    },
    "Lewis": {
        "rain": ("Town", "刘易斯镇长雨天常在镇长屋或杂货店"),
        "morning": ("Town", "刘易斯上午在镇长屋门前菜园或镇广场巡视"),
        "afternoon": ("Town", "刘易斯下午常去杂货店或星之果实餐吧"),
    },
    "Abigail": {
        "rain": ("SeedShop", "雨天阿比盖尔常在皮埃尔杂货店楼上或餐吧"),
        "morning": ("Town", "阿比盖尔上午常在杂货店或小镇桥边"),
        "afternoon": ("Mountain", "晴天下午阿比盖尔有时会去山区湖边或镇广场"),
    },
    "Linus": {
        "rain": ("Mountain", "莱纳斯一直在山区矿洞西侧的帐篷附近"),
        "morning": ("Mountain", "莱纳斯清晨就在山区帐篷与山湖边"),
        "afternoon": ("Mountain", "莱纳斯全天基本都在山区活动"),
    },
}


def parse_clock_int(clock_str: str) -> int:
    """把 '09:30' / '23:30' 转为星露谷整数时间 930 / 2330。"""
    digits = "".join(ch for ch in str(clock_str) if ch.isdigit())
    return int(digits) if digits else 600


def check_shop_open(shop_id: str, weekday: int, clock_int: int) -> Tuple[bool, str]:
    """零 Token 查表判断商店此刻是否开门，防止数字人白跑一趟吃闭门羹。"""
    spec = SHOP_HOURS.get(shop_id)
    if spec is None:
        return True, "非限时商店区域"
    if weekday in spec["closed_weekdays"]:
        return False, f"{spec['name']} 今天公休（weekday={weekday}），不要白跑！"
    if clock_int < spec["open"]:
        return False, f"{spec['name']} 还没开门（营业时间 {spec['open']:04d}-{spec['close']:04d}）"
    if clock_int >= spec["close"]:
        return False, f"{spec['name']} 已经打烊了（营业时间 {spec['open']:04d}-{spec['close']:04d}）"
    return True, f"{spec['name']} 正在营业中"


def lookup_npc_hint(npc_name: str, weather: str, clock_int: int) -> Dict[str, str]:
    """根据 NPC 名字、天气与时间给出最可能所在地图，供主 LLM 快速决定 travel_to。"""
    key = next((k for k in NPC_SCHEDULE_HINTS if k.lower() == npc_name.strip().lower()), None)
    if key is None:
        return {"likely_map": "Town", "hint": f"未收录 {npc_name} 精确日程，可先去 Town 镇广场碰碰运气"}
    slot = "rain" if ("雨" in weather or "rain" in weather.lower()) else ("morning" if clock_int < 1300 else "afternoon")
    loc, hint = NPC_SCHEDULE_HINTS[key][slot]
    return {"likely_map": loc, "hint": hint}


def evaluate_curfew_and_vitals(
    clock_int: int,
    energy: int,
    max_energy: int,
    health: int,
    max_health: int,
    current_map: str,
) -> Dict[str, Any]:
    """
    时间与生命值硬守护：
    - health < 25% 或 energy < 10% -> P0 紧急警报；
    - clock >= 2330 且不在 FarmHouse -> P0 强制自动启动 WorldGraph 回家睡觉；
    - clock >= 2230 且不在 FarmHouse -> 软提醒该收尾回家了。
    """
    if max_health > 0 and (health / max_health) < 0.25:
        return {"level": "P0_VITALS", "action": "eat_or_retreat", "reason": f"血量危险 ({health}/{max_health})"}
    if clock_int >= 2330 and current_map != "FarmHouse":
        return {"level": "P0_CURFEW", "action": "force_return_farmhouse", "reason": "已到 23:30 防晕倒红线，立刻回家睡觉！"}
    if max_energy > 0 and (energy / max_energy) < 0.10:
        return {"level": "P0_VITALS", "action": "eat_or_rest", "reason": f"体力见底 ({energy}/{max_energy})"}
    if clock_int >= 2230 and current_map != "FarmHouse":
        return {"level": "SOFT_CURFEW", "action": "wrap_up_and_go_home", "reason": "已经 22:30 了，手头忙完准备回农舍睡觉"}
    return {"level": "OK", "action": "continue", "reason": "状态良好"}


if __name__ == "__main__":
    ok_wed, msg_wed = check_shop_open("SeedShop", weekday=3, clock_int=1030)
    ok_thu, msg_thu = check_shop_open("SeedShop", weekday=4, clock_int=1030)
    assert ok_wed is False and ok_thu is True
    curfew = evaluate_curfew_and_vitals(2330, 120, 270, 90, 100, "Mine")
    assert curfew["level"] == "P0_CURFEW"
    print(f"[PASS] 商店查表：{msg_wed} | {msg_thu}")
    print(f"[PASS] NPC 线索：{lookup_npc_hint('Penny', '晴天', 1000)}")
    print(f"[PASS] 宵禁守护：{curfew}")
