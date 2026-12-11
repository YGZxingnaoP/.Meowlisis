"""真实世界索引：把 Mod 只读导出的 datasets/real_world 变成运行时/训练共用的查询层。"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .world_entities import WorldEntitiesMixin
from .world_farm import WorldFarmMixin
from .world_index import (
    AREA_BY_MAP,
    DEFAULT_DATA_DIR,
    MINE_MAPS,
    PLUGIN_ROOT,
    SHOP_MAPS,
    MapInfo,
    WorldIndexMixin,
)

__all__ = [
    "WorldData",
    "MapInfo",
    "get_world_data",
    "DEFAULT_DATA_DIR",
    "PLUGIN_ROOT",
    "AREA_BY_MAP",
    "SHOP_MAPS",
    "MINE_MAPS",
]

@dataclass
class WorldData(WorldIndexMixin, WorldFarmMixin, WorldEntitiesMixin):
    data_dir: Path = DEFAULT_DATA_DIR
    locations: Dict[str, MapInfo] = field(default_factory=dict)
    _maps: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    _map_index: Dict[str, Path] = field(default_factory=dict)
    fishing: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    npcs: List[Dict[str, Any]] = field(default_factory=list)
    pets: List[Dict[str, Any]] = field(default_factory=list)
    graph_edges: List[Dict[str, Any]] = field(default_factory=list)
    graph_nodes: List[Dict[str, Any]] = field(default_factory=list)
    special: Dict[str, Any] = field(default_factory=dict)
    festival_truth: Dict[str, Any] = field(default_factory=dict)
    live_weather: str = "sun"
    live_clock: int = 600
    live_map: str = ""
    npc_obs: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    npc_sched_archive: Dict[str, Dict[int, Dict[str, Any]]] = field(default_factory=dict)
    _adj: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    _crop_index: Optional[Dict[str, List[Dict[str, Any]]]] = None
    _forage_index: Optional[Dict[str, List[Dict[str, Any]]]] = None
    _game_data: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    _farm_plots_cache: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    _map_synced_at: Dict[str, float] = field(default_factory=dict)
    _dirty_maps: set = field(default_factory=set)
    _lock: threading.RLock = field(default_factory=threading.RLock)
    loaded: bool = False

    def mark_synced(self, name: str) -> None:
        """记录一张图刚从游戏拉回实时数据，并清掉脏标记。"""
        if not name:
            return
        with self._lock:
            self._map_synced_at[name] = time.time()
            self._dirty_maps.discard(name)

    def mark_dirty(self, name: str) -> None:
        """寻路破障改动了地图内存态：标记该图需要下一次 force 刷新。"""
        if not name:
            return
        with self._lock:
            self._dirty_maps.add(name)

    def is_dirty(self, name: str) -> bool:
        with self._lock:
            return bool(name) and name in self._dirty_maps

    def synced_at(self, name: str) -> float:
        with self._lock:
            return float(self._map_synced_at.get(name, 0.0) or 0.0)

_GLOBAL: Optional[WorldData] = None

def get_world_data(data_dir: Optional[Path | str] = None, reload: bool = False) -> WorldData:
    global _GLOBAL
    if _GLOBAL is None or reload:
        _GLOBAL = WorldData(data_dir=Path(data_dir) if data_dir else DEFAULT_DATA_DIR).load()
    return _GLOBAL
