"""联机社交层：热同步、多小屋语义、聊天分级响应与 mp_* 能力。

单机存档下 meta.multiplayer 为 null，这里的对象会被整体跳过（零副作用）。
"""
from __future__ import annotations

from .mp_sync import (
    MultiplayerSync,
    configure_mp,
    get_mp_sync,
    mp_home_map,
    mp_is_active,
)
from .mp_services import run_mp_service
from .mp_director import MpDirector

__all__ = [
    "MultiplayerSync",
    "MpDirector",
    "configure_mp",
    "get_mp_sync",
    "mp_home_map",
    "mp_is_active",
    "run_mp_service",
]
