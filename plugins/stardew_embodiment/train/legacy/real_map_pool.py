# -*- coding: utf-8 -*-
"""真实地图池：把 datasets/real_world/maps/*.json 转成 MoveDecision 的 8 通道网格。

所有尺寸/碰撞/可交互格都来自游戏内 WorldDump 导出，不在这里生成假地图。
"""
from __future__ import annotations

import json
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np


@dataclass
class RealMap:
    name: str
    width: int
    height: int
    channels: np.ndarray  # (8, H, W) float32
    passable: np.ndarray  # (H, W) bool

    @property
    def passable_cells(self) -> List[tuple]:
        ys, xs = np.where(self.passable)
        return list(zip(xs.tolist(), ys.tolist()))


def _is_destructible(name: str, kind: str) -> bool:
    name_l = (name or "").lower()
    return (
        kind in ("Tree", "Grass", "Bush", "ResourceClump")
        or "weeds" in name_l
        or "stone" in name_l
        or "boulder" in name_l
        or "rock" in name_l
        or "twig" in name_l
        or "branch" in name_l
    )


def build_map(loc: Dict[str, object]) -> Optional[RealMap]:
    width = int(loc.get("width") or 0)
    height = int(loc.get("height") or 0)
    passability = loc.get("passability") or []
    if width <= 0 or height <= 0 or len(passability) < height:
        return None
    passable = np.zeros((height, width), dtype=bool)
    touch_warp = np.zeros((height, width), dtype=bool)
    closed_door = np.zeros((height, width), dtype=bool)
    for y in range(height):
        row = passability[y] or []
        for x in range(min(width, len(row))):
            info = row[x] or {}
            passable[y, x] = bool(info.get("passable"))
            touch_warp[y, x] = bool(info.get("touch_warp"))
            closed_door[y, x] = bool(info.get("closed_door"))

    # 真实游戏规则：踩上去会 Warp 的格子不能当普通路走；关着的室内门可以由
    # Mod 的 move_to 打开，按条件通行处理。两者都来自游戏导出，不在这里猜。
    effective = passable & ~touch_warp

    ch = np.zeros((8, height, width), dtype=np.float32)
    ch[0] = np.where(effective, 1.0, 0.0)
    ch[1] = np.where(effective, 0.0, 1.0)
    for y in range(height):
        for x in range(width):
            if closed_door[y, x] and not touch_warp[y, x]:
                ch[0, y, x] = 0.4
                ch[1, y, x] = 0.0
                ch[2, y, x] = 1.0

    def add(x: int, y: int, kind: str, destructive: bool, cost: float = 0.0) -> None:
        if not (0 <= x < width and 0 <= y < height):
            return
        ch[2, y, x] = max(ch[2, y, x], 1.0 if kind else 0.0)
        ch[3, y, x] = min(1.0, ch[3, y, x] + 0.5)
        if destructive:
            ch[4, y, x] = 1.0
            ch[5, y, x] = max(ch[5, y, x], min(1.0, cost / 5.0))
            # 真实碰撞优先：能站上去的草/杂草仍是可通行；只有原本不可站的树/石才是 conditional
            if effective[y, x]:
                ch[0, y, x] = 1.0
                ch[1, y, x] = 0.0
            else:
                ch[0, y, x] = 0.4
                ch[1, y, x] = 1.0

    for obj in loc.get("objects") or []:
        name = str(obj.get("name") or "")
        add(
            int(obj.get("x") or 0),
            int(obj.get("y") or 0),
            "object",
            _is_destructible(name, "Object"),
            2.0 if "stone" in name.lower() else 1.0,
        )
    for tf in loc.get("terrain_features") or []:
        kind = str(tf.get("type") or "")
        x, y = int(tf.get("x") or 0), int(tf.get("y") or 0)
        if kind == "Tree":
            growth = int(tf.get("growth") or 0)
            add(x, y, "tree", True, 1.0 if growth <= 2 or tf.get("stump") else 3.0)
        elif kind == "HoeDirt":
            add(x, y, "crop", False, 0.0)
        elif kind in ("Grass", "Bush"):
            add(x, y, kind.lower(), True, 1.0)
    for rc in loc.get("resource_clumps") or []:
        add(int(rc.get("x") or 0), int(rc.get("y") or 0), "resource_clump", True, 3.0)
    for b in loc.get("buildings") or []:
        add(int(b.get("x") or 0), int(b.get("y") or 0), "building", False, 0.0)
    for f in loc.get("furniture") or []:
        add(int(f.get("x") or 0), int(f.get("y") or 0), "furniture", False, 0.0)
    for tp in loc.get("tile_properties") or []:
        props = tp.get("props") or {}
        if props.get("Action") or props.get("TouchAction"):
            add(int(tp.get("x") or 0), int(tp.get("y") or 0), "tile_action", False, 0.0)

    # NPC/怪物/宠物/农场动物都是真实动态障碍：模型必须学会绕开或贴脸交互，
    # 不能只按静态地形训练。
    for npc in list(loc.get("characters") or []) + list(loc.get("animals") or []):
        x, y = int(npc.get("x") or 0), int(npc.get("y") or 0)
        if 0 <= x < width and 0 <= y < height:
            ch[1, y, x] = 1.0
            ch[6, y, x] = 1.0
            ch[2, y, x] = 1.0

    return RealMap(str(loc.get("name") or ""), width, height, ch, effective)


class RealMapPool:
    def __init__(self, data_dir: str | Path, min_passable: int = 30, seed: int = 2026) -> None:
        self.data_dir = Path(data_dir)
        self.maps: List[RealMap] = []
        self.rng = random.Random(seed)
        paths = sorted((self.data_dir / "maps").glob("*.json"))
        mines_dir = self.data_dir / "mines"
        if mines_dir.is_dir():
            paths += sorted(mines_dir.glob("level_*.json"))
        for path in paths:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                loc = payload.get("location") or {}
                mp = build_map(loc)
                if mp and len(mp.passable_cells) >= min_passable:
                    self.maps.append(mp)
            except Exception:  # noqa: BLE001
                continue
        if not self.maps:
            raise RuntimeError(f"没有可用的真实地图: {self.data_dir}")

    def sample(self, rng: Optional[random.Random] = None) -> RealMap:
        return (rng or self.rng).choice(self.maps)

    def by_name(self, name: str) -> Optional[RealMap]:
        for mp in self.maps:
            if mp.name == name:
                return mp
        return None


if __name__ == "__main__":
    import sys

    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("datasets/real_world")
    pool = RealMapPool(root)
    print(f"maps={len(pool.maps)}")
    for mp in pool.maps[:10]:
        print(mp.name, mp.width, mp.height, len(mp.passable_cells), int(mp.channels[4].sum()))
