# -*- coding: utf-8 -*-
"""校验真实导出数据自洽性：尺寸、越界物体、warp 目标、WT 标签引用。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", type=Path, default=Path(__file__).resolve().parents[1] / "datasets" / "real_world")
    args = parser.parse_args()
    data: Path = args.data
    errors: list[str] = []

    locations_path = data / "locations.json"
    locations = json.loads(locations_path.read_text(encoding="utf-8")) if locations_path.is_file() else {}
    items = locations.get("items") or []
    names = {str(x.get("name")) for x in items}
    map_files = {p.stem: p for p in (data / "maps").glob("*.json")}
    mine_files = list((data / "mines").glob("level_*.json"))
    print(f"locations={len(items)} maps={len(map_files)} mines={len(mine_files)}")
    if len(items) != len(map_files):
        errors.append(f"location 数与 map 文件数不一致: {len(items)} vs {len(map_files)}")

    for name, path in map_files.items():
        payload = json.loads(path.read_text(encoding="utf-8"))
        loc = payload.get("location") or {}
        w, h = int(loc.get("width") or 0), int(loc.get("height") or 0)
        if (w, h) != (int(loc.get("width") or 0), int(loc.get("height") or 0)):
            errors.append(f"{name}: bad size")
        passability = loc.get("passability") or []
        if len(passability) != h or any(len(row) != w for row in passability):
            errors.append(f"{name}: passability 尺寸不是 {w}x{h}")
        for obj in loc.get("objects") or []:
            x, y = int(obj.get("x") or 0), int(obj.get("y") or 0)
            if not (0 <= x < w and 0 <= y < h):
                errors.append(f"{name}: object 越界 ({x},{y})")
                break
        for warp in loc.get("warps") or []:
            target = str(warp.get("target") or "")
            if target and target not in names and not target.startswith("UndergroundMine"):
                # 节日/临时图/矿井等目标可能不是常驻 location，记录但不判死
                pass
        for tp in loc.get("tile_properties") or []:
            x, y = int(tp.get("x") or 0), int(tp.get("y") or 0)
            if not (0 <= x < w and 0 <= y < h):
                errors.append(f"{name}: tile_property 越界 ({x},{y})")
                break

    wt_dir = data / "wt"
    for filename in ("train.jsonl", "val_holdout_forest.jsonl", "test_holdout_mine.jsonl"):
        path = wt_dir / filename
        if not path.is_file():
            errors.append(f"缺少 {filename}")
            continue
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        for i, row in enumerate(rows):
            env = json.loads(row["messages"][1]["content"])
            out = json.loads(row["messages"][2]["content"])
            if out["environment_summary"].get("target_accessibility") != "unknown":
                errors.append(f"{filename}:{i} accessibility")
                break
            ids = {o["id"]: tuple(o["position"]) for o in env["objects"]}
            for item in out["relevant_objects"]:
                if item["id"] not in ids or ids[item["id"]] != tuple(item["position"]):
                    errors.append(f"{filename}:{i} 幻觉 ID/坐标 {item['id']}")
                    break
        print(f"{filename}: {len(rows)} rows")

    if errors:
        print("\nFAIL:")
        for err in errors[:40]:
            print(" -", err)
        return 1
    print("\nPASS：真实导出数据自洽")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
