# -*- coding: utf-8 -*-
"""真实游戏 REST 客户端（StardewEmbodiment Mod · 127.0.0.1:8766）。

Python 侧唯一的执行/读取入口：状态、动作、单步、逐格世界、可钓岸边、NPC/宠物、跨图图。
不做任何"假装成功"的兜底：连不上就抛 StardewRestError，由上层决定是否提示未连接。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterable, List, Optional, Sequence


class StardewRestError(RuntimeError):
    """REST 调用失败（连接失败 / HTTP 错误 / 返回 ok=false）。"""


class StardewRestClient:
    def __init__(self, base_url: str = "http://127.0.0.1:8766", timeout: float = 20.0) -> None:
        self.base_url = (base_url or "http://127.0.0.1:8766").rstrip("/")
        self.timeout = timeout
        self._lock = threading.Lock()
        self._last_ok_ts = 0.0
        self._last_error = ""
        self._loc_cache: Dict[str, Any] = {}

    # ---------- 基础 ----------
    def _request(self, method: str, path: str, payload: Optional[Dict[str, Any]] = None, timeout: Optional[float] = None,
                 raise_on_error: bool = True) -> Dict[str, Any]:
        url = self.base_url + path
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            raise StardewRestError(f"{method} {path} HTTP {exc.code}: {body[:300]}") from exc
        except Exception as exc:  # noqa: BLE001
            self._last_error = str(exc)
            raise StardewRestError(f"游戏 REST 不可达（{url}）：{exc}") from exc
        try:
            obj = json.loads(body) if body else {}
        except Exception as exc:  # noqa: BLE001
            raise StardewRestError(f"{method} {path} 返回非 JSON：{body[:200]}") from exc
        if isinstance(obj, dict) and obj.get("ok") is False and raise_on_error:
            raise StardewRestError(f"{method} {path} 失败：{obj.get('reason') or obj.get('result') or obj}")
        self._last_ok_ts = time.time()
        return obj

    def get(self, path: str, params: Optional[Dict[str, Any]] = None, timeout: Optional[float] = None,
            raise_on_error: bool = True) -> Dict[str, Any]:
        if params:
            path = path + "?" + urllib.parse.urlencode(params)
        return self._request("GET", path, None, timeout, raise_on_error)

    def post(self, path: str, payload: Optional[Dict[str, Any]] = None, timeout: Optional[float] = None,
             raise_on_error: bool = True) -> Dict[str, Any]:
        return self._request("POST", path, payload or {}, timeout, raise_on_error)

    # ---------- 可用性 ----------
    def is_available(self, max_age_sec: float = 2.0) -> bool:
        if time.time() - self._last_ok_ts < max_age_sec:
            return True
        try:
            self.ping()
            return True
        except StardewRestError:
            return False

    def ping(self) -> Dict[str, Any]:
        return self.get("/ping", timeout=3.0)

    # ---------- 状态 / 事件 ----------
    def state(self) -> Dict[str, Any]:
        return self.get("/state", timeout=10.0)

    def events(self) -> List[Dict[str, Any]]:
        raw = self.get("/events", timeout=10.0)
        items = raw.get("items")
        if isinstance(items, list):
            return items
        return raw.get("events") or []

    # ---------- 动作 ----------
    def command(self, tool: str, args: Optional[Dict[str, Any]] = None, timeout: Optional[float] = None,
                raise_on_error: bool = False) -> Dict[str, Any]:
        resp = self.post("/command", {"tool": tool, "args": args or {}}, timeout=timeout or 180.0,
                         raise_on_error=raise_on_error)
        # 这些命令会改变地图对象/机器/作物/背包可见状态；只清地图缓存，不缓存玩家/菜单状态。
        if str(tool) in {
            "interact", "use_tool", "clear_area", "till_area", "plant_seeds", "water_crops",
            "harvest_crops", "place_item", "ship_items", "store_items", "take_items",
            "cross_warp", "travel_to", "buy", "sell", "buy_animal", "cook", "craft",
            "care_animals", "check_crab_pots", "upgrade_tool", "upgrade_house", "sleep",
        }:
            self.clear_location_cache()
        return resp

    def step(self, direction: int, steps: int = 1, timeout: float = 10.0) -> Dict[str, Any]:
        return self.post("/step", {"dir": int(direction), "steps": int(steps)}, timeout=timeout)

    def walk_path(self, tiles: Iterable[Sequence[int]], timeout: float = 120.0) -> Dict[str, Any]:
        """整段连续走（Mod 侧一个 PathFindController 走完，不逐格停顿）。"""
        payload = [[int(t[0]), int(t[1])] for t in tiles]
        return self.command("walk_path", {"tiles": payload}, timeout=timeout)

    def track_npc(self, name: str, timeout: float = 240.0) -> Dict[str, Any]:
        """追 NPC（跨图自动换图跟随，不主动对话）。"""
        return self.post("/track_npc", {"name": str(name)}, timeout=timeout)

    def load(self, save: str) -> Dict[str, Any]:
        return self.post("/load", {"save": save}, timeout=30.0)

    # ---------- 世界 ----------
    def locations(self) -> List[Dict[str, Any]]:
        return list(self.get("/world/locations", timeout=30.0).get("items") or [])

    def location(self, name: str, passability: bool = True) -> Dict[str, Any]:
        q = {"name": name, "passability": "1" if passability else "0"}
        return dict(self.get("/world/location", q, timeout=120.0).get("location") or {})

    def location_cached(self, name: str, ttl: float = 3.0, passability: bool = True) -> Dict[str, Any]:
        """静态地图/通行缓存：避免每个 task step 都让游戏主线程序列化整张图。"""
        key = f"{name}:{int(passability)}"
        now = time.time()
        hit = self._loc_cache.get(key)
        if hit and now - float(hit[0]) <= max(0.0, float(ttl)):
            return dict(hit[1])
        payload = self.location(name, passability=passability)
        self._loc_cache[key] = (now, payload)
        return dict(payload)

    def clear_location_cache(self) -> None:
        self._loc_cache.clear()

    def fishing_spots(self) -> Dict[str, Any]:
        return self.get("/world/fishing_spots", timeout=300.0)

    def npcs_and_pets(self) -> Dict[str, Any]:
        return self.get("/world/npcs_and_pets", timeout=60.0)

    def special_maps(self) -> Dict[str, Any]:
        return self.get("/world/special_maps", timeout=30.0)

    def world_graph(self) -> Dict[str, Any]:
        return self.get("/world/world_graph", timeout=120.0)

    def warp(self, name: str, x: int, y: int) -> Dict[str, Any]:
        return self.post("/world/warp", {"name": name, "x": x, "y": y}, timeout=120.0)

    def enter_mine(self, level: int) -> Dict[str, Any]:
        return self.post("/world/mine", {"level": level}, timeout=180.0)
