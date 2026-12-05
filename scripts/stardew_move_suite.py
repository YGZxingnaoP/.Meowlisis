# -*- coding: utf-8 -*-
"""MoveDecision 真实游戏多地图实测：模型逐步控制 vs A* 保底。

用法（游戏已启动且进入存档）：
    runtime\\311\\python.exe scripts\\stardew_move_suite.py

每个 case 都会：
1. 用 /world/warp 或 /world/mine 进入真实地图；
2. 从真实导出地图选一个可达目标；
3. 用 ONNX 模型逐步 /step，记录是否到达、步数、耗时；
4. 再用 A* 做一次对照。
"""
from __future__ import annotations

import asyncio
import json
import random
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "plugins" / "stardew_embodiment"))

from func.toolbox.plugins.loader import PluginLoader  # noqa: E402
from plugins.stardew_embodiment.agent.schemas import MoveDecisionTask  # noqa: E402

DATA = ROOT / "plugins" / "stardew_embodiment" / "datasets" / "real_world"
ONNX = ROOT / "plugins" / "stardew_embodiment" / "checkpoints" / "movedecision" / "movedecision_2d.onnx"


class Log:
    def info(self, *a): pass
    def warning(self, *a): print("[warn]", *a)
    def exception(self, *a): print("[exc]", *a)


class Ctx:
    config = {"game_rest_url": "http://127.0.0.1:8766", "poll_interval": 1.0}
    log = Log()
    def plugin_dir(self): return str(ROOT / "plugins" / "stardew_embodiment")
    def data_dir(self): return str(ROOT / "character" / "plugin_data" / "stardew_embodiment")
    def llm(self): return None


def load_map(name: str) -> Optional[Dict[str, Any]]:
    path = DATA / "maps" / f"{name}.json"
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8")).get("location") or {}


def passable_cells(loc: Dict[str, Any]) -> list[Tuple[int, int]]:
    w, h = int(loc.get("width") or 0), int(loc.get("height") or 0)
    passability = loc.get("passability") or []
    cells = []
    for y in range(min(h, len(passability))):
        row = passability[y] or []
        for x in range(min(w, len(row))):
            if (row[x] or {}).get("passable"):
                cells.append((x, y))
    return cells


async def wait_ready(plugin, timeout=30):
    for _ in range(timeout * 2):
        try:
            state = await asyncio.to_thread(plugin.bridge.state)
            if state.get("ready"):
                return state
        except Exception:
            pass
        await asyncio.sleep(0.5)
    return None


async def run_case(plugin, name: str, loc: Dict[str, Any], mode: str, rng: random.Random) -> Dict[str, Any]:
    cells = passable_cells(loc)
    if len(cells) < 10:
        return {"case": name, "mode": mode, "status": "skip", "reason": "地图可走格不足"}
    # 传送到真实地图的随机可走格
    start = rng.choice(cells)
    try:
        warp = await asyncio.to_thread(plugin.bridge.warp, loc.get("name"), start[0], start[1])
        if not warp.get("ok"):
            return {"case": name, "mode": mode, "status": "skip", "reason": f"warp 失败 {warp.get('reason')}"}
    except Exception as exc:
        return {"case": name, "mode": mode, "status": "skip", "reason": f"warp 异常 {exc}"}
    await asyncio.sleep(4)
    state = await asyncio.to_thread(plugin.bridge.state)
    player = (state.get("meta") or {}).get("player") or {}
    px, py = int(player.get("tile_x") or 0), int(player.get("tile_y") or 0)
    # 目标：距离 4~14 的可走格
    candidates = [
        c for c in cells
        if c != (px, py) and 4 <= abs(c[0] - px) + abs(c[1] - py) <= 14
    ]
    if not candidates:
        candidates = [c for c in cells if c != (px, py)]
    if not candidates:
        return {"case": name, "mode": mode, "status": "skip", "reason": "无目标格"}
    target = rng.choice(candidates)

    task = MoveDecisionTask(
        task_id=f"{name}_{mode}",
        action="move_to",
        target={"type": "position", "position": [target[0], target[1]], "id": f"case:{name}"},
        interaction={"authorized": False},
        path_policy={"allow_destroy_obstacles": False, "max_break_cost": 0},
    )
    plugin.move_service.mode = mode
    started = time.time()
    result = await plugin.move_service.execute_task(task, plugin.bridge)
    elapsed = time.time() - started
    after = await asyncio.to_thread(plugin.bridge.state)
    ap = (after.get("meta") or {}).get("player") or {}
    final = (int(ap.get("tile_x") or 0), int(ap.get("tile_y") or 0))
    return {
        "case": name,
        "mode": mode,
        "start": [px, py],
        "target": list(target),
        "final": list(final),
        "status": result.status,
        "target_reached": result.target_reached,
        "steps": result.steps_taken,
        "seconds": round(elapsed, 2),
        "reason": result.failure_reason,
    }


async def main() -> int:
    rng = random.Random(2026)
    plugin = PluginLoader(str(ROOT / "plugins")).load("stardew_embodiment")
    plugin.setup(Ctx())
    state = await wait_ready(plugin)
    if state is None:
        print("游戏未就绪：先启动星露谷并进入存档")
        return 1
    plugin.move_service._try_load_onnx(str(ONNX))
    print("onnx", plugin.move_service.onnx_session is not None)

    cases = [
        ("FarmHouse", load_map("FarmHouse")),
        ("Farm", load_map("Farm")),
        ("SeedShop", load_map("SeedShop")),
        ("Town", load_map("Town")),
        ("Forest", load_map("Forest")),
        ("Mountain", load_map("Mountain")),
        ("Mine", load_map("Mine")),
    ]
    rows = []
    for name, loc in cases:
        if not loc:
            continue
        rows.append(await run_case(plugin, name, loc, "model", rng))
        rows.append(await run_case(plugin, name, loc, "astar", rng))

    # 矿洞一层：真实 MineShaft 生成图
    try:
        mine = await asyncio.to_thread(plugin.bridge.mine, 5)
        if mine.get("ok"):
            rows.append(await run_case(plugin, "UndergroundMine5", mine.get("location") or {}, "model", rng))
    except Exception as exc:
        rows.append({"case": "UndergroundMine5", "mode": "model", "status": "skip", "reason": str(exc)})

    for row in rows:
        print(json.dumps(row, ensure_ascii=False))
    ok = sum(1 for r in rows if r.get("status") == "completed")
    print(f"\n完成 {ok}/{len(rows)}")
    plugin.teardown()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
