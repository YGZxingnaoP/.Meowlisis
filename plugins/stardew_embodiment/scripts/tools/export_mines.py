# -*- coding: utf-8 -*-
"""真实矿洞采样：逐层进入 MineShaft，导出每层真实地图/碰撞/物体/怪物。

Mine 1-120 是普通矿洞；121+ 进入骷髅洞穴（按游戏实际 enterMine 行为）。
矿洞每层布局由游戏随机生成，本脚本保存的是真实生成结果，不是模拟图。
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_BASE = "http://127.0.0.1:8766"


def _post(url: str, payload: dict, timeout: float = 120) -> dict:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[2] / "datasets" / "real_world" / "mines")
    parser.add_argument("--start", type=int, default=1)
    parser.add_argument("--end", type=int, default=120)
    parser.add_argument("--repeats", type=int, default=1)
    args = parser.parse_args()

    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {"levels": [], "errors": [], "start": args.start, "end": args.end}
    for level in range(args.start, args.end + 1):
        for repeat in range(args.repeats):
            started = time.time()
            try:
                payload = _post(args.base + "/world/mine", {"level": level})
                if not payload.get("ok"):
                    raise RuntimeError(str(payload.get("reason") or "unknown"))
                loc = payload.get("location") or {}
                name = f"level_{level:03d}_{repeat}.json"
                (out / name).write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                manifest["levels"].append(
                    {
                        "level": level,
                        "repeat": repeat,
                        "name": loc.get("name"),
                        "type": loc.get("type"),
                        "width": loc.get("width"),
                        "height": loc.get("height"),
                        "objects": len(loc.get("objects") or []),
                        "characters": len(loc.get("characters") or []),
                        "file": name,
                        "elapsed": round(time.time() - started, 2),
                    }
                )
                print(f"[mine {level:3d}/{args.end}] {loc.get('width')}x{loc.get('height')} "
                      f"objs={len(loc.get('objects') or [])} mobs={len(loc.get('characters') or [])} "
                      f"{time.time() - started:.2f}s")
            except Exception as exc:  # noqa: BLE001
                manifest["errors"].append({"level": level, "repeat": repeat, "error": str(exc)})
                print(f"[mine {level:3d}] FAIL {exc}")

    # 回到农场，避免把角色留在矿洞
    try:
        _post(args.base + "/world/warp", {"name": "Farm", "x": 64, "y": 15})
    except Exception:
        pass
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"完成：{out} | levels={len(manifest['levels'])} errors={len(manifest['errors'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
