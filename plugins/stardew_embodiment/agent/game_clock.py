# -*- coding: utf-8 -*-
"""游戏刻 ↔ 现实时间：统一口径，避免模型把 740 当成 7:40 或把现实分钟当游戏分钟。

星露谷默认 1 个游戏 10 分钟 ≈ 现实 7 秒：
- 1 游戏小时 ≈ 现实 42 秒
- 6:00–24:00 ≈ 现实 12.6 分钟
所有计划用游戏刻（HH:MM）；现实秒只用于移动/动作耗时估算与超时。
"""
from __future__ import annotations

import re
from typing import Any, Optional, Tuple

GAME_MINUTES_PER_TEN = 10.0
REAL_SECONDS_PER_TEN = 7.0
REAL_SECONDS_PER_GAME_MINUTE = REAL_SECONDS_PER_TEN / GAME_MINUTES_PER_TEN  # 0.7

_WINDOW_RE = re.compile(
    r"(?:by|until|before|到|至|前)\s*([0-2]?\d[:：][0-5]\d|[0-2]\d[0-5]\d)",
    re.IGNORECASE,
)


def parse_clock(value: Any) -> int:
    """740 / '07:40' / '7:40' / '0740' -> 740；非法返回 600。"""
    if isinstance(value, (int, float)):
        n = int(value)
        return n if 0 <= n <= 2600 else 600
    s = str(value or "").strip()
    if not s:
        return 600
    m = re.fullmatch(r"(\d{1,2})[:：](\d{2})", s)
    if m:
        return int(m.group(1)) * 100 + int(m.group(2))
    digits = re.sub(r"\D", "", s)
    return int(digits) if digits else 600


def format_clock(value: Any) -> str:
    n = parse_clock(value)
    return f"{n // 100:02d}:{n % 100:02d}"


def clock_minutes(value: Any) -> int:
    """游戏刻 -> 当天游戏分钟（6:00 = 360，24:00 = 1440，25:00 = 1500）。"""
    n = parse_clock(value)
    h, m = n // 100, n % 100
    return h * 60 + m


def minutes_left_today(value: Any, curfew: int = 2400) -> int:
    return max(0, clock_minutes(curfew) - clock_minutes(value))


def game_minutes_to_real_seconds(minutes: float) -> float:
    return max(0.0, float(minutes)) * REAL_SECONDS_PER_GAME_MINUTE


def real_seconds_to_game_minutes(seconds: float) -> float:
    return max(0.0, float(seconds)) / REAL_SECONDS_PER_GAME_MINUTE


def parse_window(stop_condition: Any) -> Optional[Tuple[int, int]]:
    """从 stop_condition 提取 'by 17:00' 这类截止；返回 (当前不可知, end)。"""
    s = str(stop_condition or "")
    m = _WINDOW_RE.search(s)
    if not m:
        return None
    end = parse_clock(m.group(1))
    return (0, end) if end >= 0 else None


def travel_estimate_seconds(tiles: int, cross_map: bool = False,
                            seconds_per_tile: float = 0.25, map_overhead: float = 8.0) -> float:
    """MD 走路约 0.24s/格；跨图加一次门/换图开销。"""
    return max(0, int(tiles)) * float(seconds_per_tile) + (map_overhead if cross_map else 0.0)


def feasible_window(now_clock: Any, end_clock: Any, travel_tiles: int = 0,
                    action_seconds: float = 0.0, cross_map: bool = False,
                    buffer: float = 1.25) -> Tuple[bool, float]:
    """在开始任务前估算能否在 end_clock 前完成；返回 (是否可行, 预计游戏分钟)。

    只用于“不要开始一个注定超时的任务”，不替代执行中的真实计时。
    """
    est_real = (travel_estimate_seconds(travel_tiles, cross_map) + max(0.0, action_seconds)) * float(buffer)
    est_game_min = real_seconds_to_game_minutes(est_real)
    left = clock_minutes(end_clock) - clock_minutes(now_clock)
    return (est_game_min <= left), est_game_min


def time_brief(now_clock: Any, curfew: int = 2400) -> dict:
    """给 prompt 的时间块：游戏刻、剩余游戏分钟、现实换算。"""
    return {
        "game_clock": format_clock(now_clock),
        "minutes_left_today": minutes_left_today(now_clock, curfew),
        "real_time_note": "游戏内 10 分钟≈现实 7 秒；1 游戏小时≈现实 42 秒；6:00–24:00≈现实 12–13 分钟",
    }
