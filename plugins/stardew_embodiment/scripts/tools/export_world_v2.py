# -*- coding: utf-8 -*-
"""v2 真实世界抓取：可钓岸边 / NPC 与宠物实时归属及日程 / 特殊地图 / 跨图连通图。

数据全部由游戏内 Mod 的只读端点返回（REST 8766），Python 侧不推断任何坐标。
游戏必须已进入存档。

用法（游戏运行中）：
    runtime\\311\\python.exe plugins\\stardew_embodiment\\tools\\export_world_v2.py
    ... --snapshot-only        # 只追加一份 NPC/宠物时刻快照（用于多时段采样）

输出：
    datasets/real_world/fishing_spots.json
    datasets/real_world/npcs_and_pets.json
    datasets/real_world/npc_snapshots/<season>_<day>_<clock>.json
    datasets/real_world/special_maps.json
    datasets/real_world/world_graph.json
    datasets/real_world/manifest_v2.json
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional


DEFAULT_BASE = "http://127.0.0.1:8766"
OUT_DIR = Path(__file__).resolve().parents[2] / "datasets" / "real_world"


def _get(url: str, timeout: float = 300.0, retries: int = 2) -> Dict[str, Any]:
    last: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < retries:
                time.sleep(2.0 * (attempt + 1))
    raise RuntimeError(f"GET {url} 失败: {last}")


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def snapshot_name(npc_pets: Dict[str, Any]) -> str:
    season = str(npc_pets.get("season") or "unknown")
    day = int(npc_pets.get("day") or 0)
    clock = int(npc_pets.get("time") or 0)
    return f"{season}_{day:02d}_{clock:04d}"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument("--out", type=Path, default=OUT_DIR)
    parser.add_argument("--snapshot-only", action="store_true", help="只抓一份 NPC/宠物快照")
    parser.add_argument("--map-name", default="FarmHouse", help="采样时报告给 /world/location 的地点")
    args = parser.parse_args()

    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = time.time()
    manifest: Dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "base": args.base,
        "endpoints": {},
    }

    # 1) NPC / 宠物实时归属 + 当日真实日程（每次都抓，用于多时段快照）
    npc_pets = _get(args.base + "/world/npcs_and_pets")
    name = snapshot_name(npc_pets)
    _write(out / "npc_snapshots" / f"{name}.json", npc_pets)
    _write(out / "npcs_and_pets.json", npc_pets)
    manifest["endpoints"]["npcs_and_pets"] = {
        "snapshot": name,
        "npcs": len(npc_pets.get("npcs") or []),
        "pets": len(npc_pets.get("pets") or []),
        "weekday": npc_pets.get("weekday"),
        "weather": npc_pets.get("weather"),
        "time": npc_pets.get("time"),
    }
    print(f"[npcs_and_pets] {name} npcs={len(npc_pets.get('npcs') or [])} pets={len(npc_pets.get('pets') or [])}")

    if args.snapshot_only:
        (out / f"snapshot_manifest_{name}.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"完成（仅快照）：{name}")
        return 0

    # 2) 真实可钓岸边
    fishing = _get(args.base + "/world/fishing_spots")
    _write(out / "fishing_spots.json", fishing)
    locs = fishing.get("locations") or {}
    total = sum(len(v) for v in locs.values())
    manifest["endpoints"]["fishing_spots"] = {"locations": len(locs), "spots": total}
    print(f"[fishing_spots] locations={len(locs)} spots={total}")

    # 3) 特殊地图状态（节日 / 危险矿洞 / 当前矿层）
    special = _get(args.base + "/world/special_maps", timeout=60)
    _write(out / "special_maps.json", special)
    manifest["endpoints"]["special_maps"] = {k: special.get(k) for k in ("is_festival", "festival_id", "is_dangerous_mine", "mine_level")}
    print(f"[special_maps] festival={special.get('is_festival')} dangerous={special.get('is_dangerous_mine')}")

    # 4) 跨图连通图（真实 warps + 建筑门）
    graph = _get(args.base + "/world/world_graph", timeout=120)
    _write(out / "world_graph.json", graph)
    manifest["endpoints"]["world_graph"] = {"nodes": len(graph.get("nodes") or []), "edges": len(graph.get("edges") or [])}
    print(f"[world_graph] nodes={len(graph.get('nodes') or [])} edges={len(graph.get('edges') or [])}")

    # 5) 玩家当前状态快照（用于真实 player_context）
    try:
        state = _get(args.base + "/state", timeout=30)
        _write(out / "state_snapshot.json", state)
        manifest["endpoints"]["state"] = {"ready": state.get("ready"), "save": state.get("save")}
    except Exception as exc:  # noqa: BLE001
        manifest["endpoints"]["state"] = {"error": str(exc)}

    # 6) 采样地点地图（可选，仅当本地没有时）
    loc_path = out / "maps" / f"{args.map_name}.json"
    if not loc_path.is_file():
        try:
            dump = _get(args.base + "/world/location?name=" + urllib.parse.quote(args.map_name, safe=""))
            _write(out / "maps" / f"{args.map_name}.json", dump)
        except Exception as exc:  # noqa: BLE001
            manifest["endpoints"]["map"] = {"error": str(exc)}

    manifest["elapsed_sec"] = round(time.time() - started, 2)
    _write(out / "manifest_v2.json", manifest)
    print(f"\n完成：{out}（{manifest['elapsed_sec']}s）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
