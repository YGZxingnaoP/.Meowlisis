# -*- coding: utf-8 -*-
"""训练/推理 8 通道一致性检查：遍历全部真实地图，比较 real_map_pool 与 MapManager。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins" / "stardew_embodiment"))
sys.path.insert(0, str(ROOT / "plugins" / "stardew_embodiment" / "train"))

from agent.map_manager import MapManager  # noqa: E402
from real_map_pool import build_map  # noqa: E402

DATA = ROOT / "plugins" / "stardew_embodiment" / "datasets" / "real_world"


def main() -> int:
    paths = sorted((DATA / "maps").glob("*.json"))
    mines = sorted((DATA / "mines").glob("level_*.json"))
    bad = []
    for path in paths + mines:
        loc = json.loads(path.read_text(encoding="utf-8")).get("location") or {}
        name = str(loc.get("name") or path.stem)
        mp = build_map(loc)
        if mp is None:
            continue
        m = MapManager()
        m.export_root = DATA
        m.ensure_map(name)
        if (m.width, m.height) != (mp.width, mp.height):
            bad.append((name, "size", (m.width, m.height), (mp.width, mp.height)))
            continue
        ch = m.to_channels_2d((0, 0))
        for idx in (0, 1, 3, 4, 5):
            a = np.asarray(ch[idx])
            b = mp.channels[idx]
            n = int((np.abs(a - b) > 0.01).sum())
            if n:
                bad.append((name, f"ch{idx}", n))
    if bad:
        for item in bad[:40]:
            print("BAD", item)
        print(f"FAIL {len(bad)}")
        return 1
    print(f"PASS {len(paths) + len(mines)} maps：静态通道完全一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
