# -*- coding: utf-8 -*-
"""从正在运行的 Stardew Valley 1.6.15 + StardewEmbodiment 执行层导出真实世界数据。

数据来源全部是游戏内对象（GameLocation / xTile.Map / isCollidingPosition），
Python 侧不推断任何地图尺寸、坐标、碰撞或交互规则。

用法（游戏必须已进入存档）：
    runtime\\311\\python.exe plugins\\stardew_embodiment\\tools\\export_real_world.py
    ... --only-locations
    ... --only-assets
    ... --force

输出：
    datasets/real_world/locations.json          87 个 GameLocation 的元数据
    datasets/real_world/maps/<name>.json        每个地点的逐格图层/属性/碰撞/物体/NPC
    datasets/real_world/assets/<asset>.json     563 个 Maps/* 资源的原始图层
    datasets/real_world/manifest.json           数量、哈希、错误、耗时
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_BASE = "http://127.0.0.1:8766"
GAME_DIR = Path(r"D:\.MYGames\StardewValley\X0015_v1.6.15.0\X0015\game\Stardew Valley")
CONTENT_HASHES = GAME_DIR / "Content" / "ContentHashes.json"


def _get(url: str, timeout: float = 180.0, retries: int = 2) -> str:
    last: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                return resp.read().decode("utf-8")
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"GET {url} 失败: {last}")


def _post(url: str, payload: Dict[str, Any], timeout: float = 60.0) -> str:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8")


def _safe(name: str) -> str:
    name = name.replace("\\", "/")
    name = name[:-4] if name.lower().endswith(".xnb") else name
    name = name.replace("/", "__")
    return re.sub(r'[<>:"|?*]', "_", name)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def _load_hashes() -> Dict[str, str]:
    if not CONTENT_HASHES.is_file():
        return {}
    raw = json.loads(CONTENT_HASHES.read_text(encoding="utf-8"))
    return {str(k): str(v) for k, v in raw.items()}


def export_locations(base: str, out: Path, force: bool) -> Dict[str, Any]:
    raw = _get(base + "/world/locations", timeout=60)
    payload = json.loads(raw)
    if not payload.get("ok"):
        raise RuntimeError(f"/world/locations 返回失败: {payload}")
    items = payload.get("items") or []
    _write_json(out / "locations.json", payload)
    print(f"[locations] {len(items)} 个 GameLocation")

    errors = []
    for i, item in enumerate(items, 1):
        name = str(item.get("name") or "")
        if not name:
            continue
        path = out / "maps" / f"{_safe(name)}.json"
        if path.is_file() and not force:
            print(f"[map {i}/{len(items)}] skip {name}")
            continue
        started = time.time()
        try:
            url = base + "/world/location?name=" + urllib.parse.quote(name, safe="")
            body = _get(url, timeout=300)
            data = json.loads(body)
            if not data.get("ok"):
                raise RuntimeError(str(data.get("reason") or "unknown"))
            _write_json(path, data)
            loc = data.get("location") or {}
            print(
                f"[map {i}/{len(items)}] {name} {loc.get('width')}x{loc.get('height')} "
                f"{time.time() - started:.2f}s -> {path.name}"
            )
        except Exception as exc:  # noqa: BLE001
            errors.append({"name": name, "error": str(exc)})
            print(f"[map {i}/{len(items)}] FAIL {name}: {exc}")
    return {"items": items, "errors": errors}


def export_assets(base: str, out: Path, symbols: Dict[str, str], force: bool) -> Dict[str, Any]:
    assets = sorted(k for k in symbols if k.startswith("Maps/"))
    print(f"[assets] {len(assets)} 个 Maps/* 资源")
    errors = []
    ok = 0
    for i, asset in enumerate(assets, 1):
        asset_name = asset[:-4] if asset.lower().endswith(".xnb") else asset
        path = out / "assets" / f"{_safe(asset)}.json"
        if path.is_file() and not force:
            ok += 1
            continue
        started = time.time()
        try:
            url = base + "/world/asset?asset=" + urllib.parse.quote(asset_name, safe="")
            body = _get(url, timeout=300)
            data = json.loads(body)
            if not data.get("ok"):
                raise RuntimeError(str(data.get("reason") or "not a map"))
            _write_json(path, data)
            ok += 1
            if i % 25 == 0 or i == len(assets):
                print(f"[assets {i}/{len(assets)}] {asset_name} {time.time() - started:.2f}s")
        except Exception as exc:  # noqa: BLE001
            errors.append({"asset": asset, "error": str(exc)})
            if i % 25 == 0:
                print(f"[assets {i}/{len(assets)}] fail {asset_name}: {exc}")
    return {"total": len(assets), "ok": ok, "errors": errors}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[1] / "datasets" / "real_world")
    parser.add_argument("--only-locations", action="store_true")
    parser.add_argument("--only-assets", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    started = time.time()
    symbols = _load_hashes()

    manifest: Dict[str, Any] = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "base": args.base,
        "game_dir": str(GAME_DIR),
        "content_hashes_count": len(symbols),
    }
    if not args.only_assets:
        manifest["locations"] = export_locations(args.base, out, args.force)
    if not args.only_locations:
        manifest["assets"] = export_assets(args.base, out, symbols, args.force)
    manifest["elapsed_sec"] = round(time.time() - started, 2)
    _write_json(out / "manifest.json", manifest)

    print(f"\n完成：{out}")
    if manifest.get("locations"):
        print(f"  地点错误 {len(manifest['locations']['errors'])}")
    if manifest.get("assets"):
        print(f"  资源 {manifest['assets']['ok']}/{manifest['assets']['total']}，错误 {len(manifest['assets']['errors'])}")
    print(f"  耗时 {manifest['elapsed_sec']}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
