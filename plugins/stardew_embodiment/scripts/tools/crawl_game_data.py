# -*- coding: utf-8 -*-
"""全量游戏数据爬取：把游戏 Content 里 563 张地图与 125 个非本地化 Data 资产全部导出。

原理：通过 Mod 的 `/world/asset`（xTile Map）与 `/world/game_data`（游戏自己的 Content 加载器
+ System.Text.Json）读取，等价于"解包 XNB"，但拿到的就是游戏内真正生效的对象，不手写解析。

用法（游戏运行中）：
    python scripts/tools/crawl_game_data.py                 # 地图 + Data 全量
    python scripts/tools/crawl_game_data.py --only-data
    python scripts/tools/crawl_game_data.py --only-maps --force
"""
from __future__ import annotations

import argparse
import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BASE = "http://127.0.0.1:8766"
GAME_DIR = Path(r"D:\.MYGames\StardewValley\X0015_v1.6.15.0\X0015\game\Stardew Valley")
LANGS = (".de-DE", ".es-ES", ".fr-FR", ".hu-HU", ".it-IT", ".ja-JP", ".ko-KR", ".pt-BR", ".ru-RU", ".tr-TR", ".zh-CN")


def _get(url: str, timeout: float = 300.0, retries: int = 2) -> Dict[str, Any]:
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"GET {url} 失败: {last}")


def _safe(name: str) -> str:
    name = name[:-4] if name.lower().endswith(".xnb") else name
    name = name.replace("\\", "/").replace("/", "__")
    return re.sub(r'[<>:"|?*]', "_", name)


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def _assets() -> Dict[str, str]:
    hashes = GAME_DIR / "Content" / "ContentHashes.json"
    if not hashes.is_file():
        hashes = PLUGIN_ROOT / "datasets" / "real_world" / "ContentHashes.json"
    return {str(k): str(v) for k, v in json.loads(hashes.read_text(encoding="utf-8")).items()}


def main() -> int:
    parser = argparse.ArgumentParser(description="全量导出游戏 Content（地图 + Data）")
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument("--out", type=Path, default=PLUGIN_ROOT / "datasets" / "real_world")
    parser.add_argument("--only-maps", action="store_true")
    parser.add_argument("--only-data", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    assets = _assets()
    all_maps = sorted(k for k in assets if k.startswith("Maps/"))
    data_assets = sorted(
        k for k in assets
        if k.startswith("Data/") and not any(k.endswith(lang + ".xnb") for lang in LANGS)
    )
    print(f"[assets] maps={len(all_maps)} data={len(data_assets)}", flush=True)

    out: Path = args.out
    started = time.time()
    manifest: Dict[str, Any] = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "base": args.base}

    if not args.only_data:
        maps_dir = out / "all_maps"
        ok = fail = skip = 0
        errors: List[Dict[str, str]] = []
        for i, asset in enumerate(all_maps, 1):
            name = asset[:-4] if asset.lower().endswith(".xnb") else asset
            path = maps_dir / f"{_safe(asset)}.json"
            if path.is_file() and not args.force:
                skip += 1
                continue
            try:
                # 563 个 Maps/* 里有大量 tilesheet/texture，不是 Map：直接快速跳过，不重试
                data = _get(args.base + "/world/asset?asset=" + urllib.parse.quote(name, safe=""), retries=0)
                if not data.get("ok"):
                    raise RuntimeError(str(data.get("reason") or "not a map"))
                _write(path, data)
                ok += 1
            except Exception as exc:  # noqa: BLE001
                text = str(exc)
                if "not a map" in text or "404" in text or "not a map" in text.lower():
                    skip += 1
                else:
                    fail += 1
                    errors.append({"asset": name, "error": text})
            if i % 50 == 0:
                print(f"[maps {i}/{len(all_maps)}] ok={ok} skip={skip} fail={fail}", flush=True)
        manifest["maps"] = {"total": len(all_maps), "ok": ok, "skip": skip, "fail": fail, "errors": errors[:200]}
        print(f"[maps] done ok={ok} skip={skip} fail={fail}", flush=True)

    if not args.only_maps:
        data_dir = out / "game_data"
        ok = fail = skip = 0
        errors: List[Dict[str, str]] = []
        table_meta: Dict[str, Any] = {}
        for i, asset in enumerate(data_assets, 1):
            name = asset[:-4] if asset.lower().endswith(".xnb") else asset
            path = data_dir / f"{_safe(asset)}.json"
            if path.is_file() and not args.force:
                skip += 1
                continue
            try:
                data = _get(args.base + "/world/game_data?asset=" + urllib.parse.quote(name, safe=""))
                if not data.get("ok"):
                    errors.append({"asset": name, "error": str(data.get("reason")), "tries": data.get("errors")})
                    fail += 1
                    continue
                _write(path, data)
                table_meta[name] = {"loaded_as": data.get("loaded_as"), "count": data.get("count")}
                ok += 1
            except Exception as exc:  # noqa: BLE001
                fail += 1
                errors.append({"asset": name, "error": str(exc)})
            if i % 20 == 0:
                print(f"[data {i}/{len(data_assets)}] ok={ok} skip={skip} fail={fail}", flush=True)
        manifest["data"] = {"total": len(data_assets), "ok": ok, "skip": skip, "fail": fail,
                            "tables": table_meta, "errors": errors[:200]}
        print(f"[data] done ok={ok} skip={skip} fail={fail}", flush=True)

    manifest["elapsed_sec"] = round(time.time() - started, 1)
    (out / "crawl_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in manifest.items() if k in ("maps", "data", "elapsed_sec")},
                     ensure_ascii=False)[:800])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
