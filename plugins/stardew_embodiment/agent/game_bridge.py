# -*- coding: utf-8 -*-
"""
GameBridge: 星露谷真实游戏 REST 客户端（StardewEmbodiment 执行层，127.0.0.1:8766）

设计边界：
- 游戏状态、动作执行、地图数据全部由游戏内 Mod 提供；Python 侧不猜地图、坐标或碰撞。
- 轮询 /state 得到真实状态，只在跨格/跨天/跨图/菜单变化时产生语义事件。
- 所有动作走 POST /command，与游戏内 52 个动作同一条路径。
- MoveDecision 的单步移动走 POST /step，不进入 LLM 工具目录。
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Awaitable, Callable, Dict, List, Optional


EventHandler = Callable[[Dict[str, Any]], Awaitable[None]]


class GameBridgeError(RuntimeError):
    pass


class SMAPIEventBridge:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8766",
        poll_interval: float = 2.0,
    ) -> None:
        self.base_url = str(base_url or "http://127.0.0.1:8766").rstrip("/")
        self.poll_interval = max(0.5, float(poll_interval or 2.0))
        self._handlers: Dict[str, List[EventHandler]] = {}
        self._event_queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue()
        self._running = False
        self.connected = False
        self.last_error = ""
        self._last_state: Dict[str, Any] = {}
        self._last_location = ""
        self._last_day = ""
        self._last_clock = ""
        self._last_player_tile = (-1, -1)
        self._last_entities: Dict[str, Any] = {}
        self._last_menu_type = ""
        self._last_save = ""

    # ---------- 事件总线 ----------
    def on(self, event_type: str, handler: EventHandler) -> None:
        self._handlers.setdefault(str(event_type), []).append(handler)

    async def push_local_event(self, event: Dict[str, Any]) -> None:
        """测试或主链路注入事件；不经过 HTTP。"""
        await self._event_queue.put(dict(event))

    async def dispatch_loop(self) -> None:
        self._running = True
        while self._running:
            event = await self._event_queue.get()
            etype = str(event.get("event") or "unknown")
            for handler in list(self._handlers.get(etype, [])) + list(self._handlers.get("*", [])):
                try:
                    await handler(event)
                except Exception:
                    # 单个 handler 失败不能拖垮整条事件链
                    continue

    # ---------- HTTP 基础 ----------
    def _request(
        self,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout: float = 20.0,
    ) -> Dict[str, Any]:
        url = self.base_url + path
        data = None
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST" if data is not None else "GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8", "replace"))
                if isinstance(body, dict):
                    body.setdefault("ok", False)
                    return body
            except Exception:
                pass
            raise GameBridgeError(f"HTTP {exc.code}: {path}") from exc
        except urllib.error.URLError as exc:
            raise GameBridgeError(f"mod 未加载或 8766 不通: {getattr(exc, 'reason', exc)}") from exc
        except Exception as exc:  # noqa: BLE001
            raise GameBridgeError(str(exc)) from exc

    # ---------- 只读 ----------
    def ping(self) -> Dict[str, Any]:
        try:
            return self._request("/ping", timeout=4)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": str(exc)}

    def state(self) -> Dict[str, Any]:
        return self._request("/state", timeout=15)

    def locations(self) -> Dict[str, Any]:
        return self._request("/world/locations", timeout=30)

    def location(self, name: str, passability: bool = True) -> Dict[str, Any]:
        q = urllib.parse.urlencode({"name": name, "passability": "1" if passability else "0"})
        return self._request("/world/location?" + q, timeout=120)

    def asset(self, asset_name: str) -> Dict[str, Any]:
        q = urllib.parse.urlencode({"asset": asset_name})
        return self._request("/world/asset?" + q, timeout=120)

    # ---------- 动作 ----------
    def command(self, tool: str, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self._request("/command", {"tool": str(tool), "args": dict(args or {})}, timeout=300)

    def step(self, direction: int, steps: int = 1) -> Dict[str, Any]:
        return self._request("/step", {"dir": int(direction), "steps": int(steps)}, timeout=30)

    def cancel(self) -> Dict[str, Any]:
        return self._request("/cancel", {}, timeout=8)

    async def cancel_async(self) -> Dict[str, Any]:
        return await asyncio.to_thread(self.cancel)

    def load_save(self, save: str = "") -> Dict[str, Any]:
        return self._request("/load", {"save": str(save or "")}, timeout=15)

    def warp(self, name: str, x: int, y: int) -> Dict[str, Any]:
        return self._request("/world/warp", {"name": str(name), "x": int(x), "y": int(y)}, timeout=120)

    def mine(self, level: int) -> Dict[str, Any]:
        return self._request("/world/mine", {"level": int(level)}, timeout=120)

    def events(self) -> Dict[str, Any]:
        return self._request("/events", timeout=8)

    def track_npc(self, name: str) -> Dict[str, Any]:
        return self._request("/track_npc", {"name": str(name)}, timeout=200)

    # ---------- 轮询与事件派生 ----------
    async def get_state_async(self) -> Dict[str, Any]:
        return await asyncio.to_thread(self.state)

    async def send_command(self, command: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """兼容旧控制器接口：command 是 52 个动作之一。"""
        return await asyncio.to_thread(self.command, command, payload)

    async def step_async(self, direction: int, steps: int = 1) -> Dict[str, Any]:
        return await asyncio.to_thread(self.step, direction, steps)

    async def poll_forever(self) -> None:
        self._running = True
        while self._running:
            try:
                state = await self.get_state_async()
                self.connected = bool(state.get("ok") and state.get("ready"))
                self.last_error = "" if self.connected else str(state.get("reason") or "not ready")
                if self.connected:
                    await self._emit_state_events(state)
                    try:
                        batch = await asyncio.to_thread(self.events)
                        for item in list(batch.get("items") or []):
                            etype = str(item.get("event") or "")
                            data = item.get("data") or {}
                            if etype and isinstance(data, dict):
                                await self._event_queue.put({"event": etype, **data})
                    except Exception:
                        pass
            except Exception as exc:  # noqa: BLE001
                self.connected = False
                self.last_error = str(exc)
            await asyncio.sleep(self.poll_interval)

    async def _emit_state_events(self, state: Dict[str, Any]) -> None:
        meta = state.get("meta") or {}
        game = meta.get("game") or {}
        player = meta.get("player") or {}
        menu = meta.get("menu") or {}
        save = str(state.get("save") or "")
        location = str(player.get("location") or "")
        day = f"{game.get('year')}-{game.get('season')}-{game.get('day')}"
        clock = _clock_text(int(game.get("time") or 0))
        tile = (int(player.get("tile_x") or -1), int(player.get("tile_y") or -1))

        await self._event_queue.put(
            {"event": "StateSnapshot", "state": state, "save": save, "connected": True}
        )

        if save != self._last_save:
            self._last_save = save
            await self._event_queue.put(
                {"event": "SaveLoaded", "save": save, "day_stamp": day, "meta": meta}
            )

        if location and location != self._last_location:
            old = self._last_location
            self._last_location = location
            await self._event_queue.put(
                {
                    "event": "MapChanged",
                    "map": location,
                    "old_map": old,
                    "player": [tile[0], tile[1]],
                    "meta": meta,
                }
            )

        if day != self._last_day:
            first = not self._last_day
            self._last_day = day
            await self._event_queue.put(
                {
                    "event": "DayStarted" if not first else "DayLoaded",
                    "day_stamp": day,
                    "weekday": _weekday_number(str(game.get("day_of_week") or "")),
                    "weather": _weather_text(game),
                    "meta": meta,
                }
            )

        if clock and clock != self._last_clock:
            self._last_clock = clock
            await self._event_queue.put(
                {
                    "event": "TimeChanged",
                    "clock": clock,
                    "weekday": _weekday_number(str(game.get("day_of_week") or "")),
                    "energy": int(player.get("energy") or 0),
                    "max_energy": int(player.get("max_energy") or 0),
                    "health": int(player.get("health") or 0),
                    "max_health": int(player.get("max_health") or 0),
                }
            )

        if tile != self._last_player_tile:
            self._last_player_tile = tile
            await self._event_queue.put(
                {"event": "PlayerMoved", "map": location, "position": [tile[0], tile[1]]}
            )

        menu_type = str(menu.get("type") or "")
        if menu_type and menu_type != self._last_menu_type:
            self._last_menu_type = menu_type
            if menu_type == "Dialogue":
                await self._event_queue.put(
                    {
                        "event": "DialogueOpened",
                        "speaker": str(menu.get("speaker") or "NPC"),
                        "text": str(menu.get("text") or ""),
                        "choices": list(menu.get("options") or []),
                        "has_more_pages": False,
                    }
                )
            else:
                await self._event_queue.put(
                    {
                        "event": "MenuOpened",
                        "menu_type": menu_type,
                        "menu": menu,
                        "money": int(player.get("money") or 0),
                        "inventory": list(meta.get("inventory") or []),
                    }
                )
        elif not menu_type:
            self._last_menu_type = ""

        entities = {}
        for npc in list(meta.get("npcs") or []):
            name = str(npc.get("name") or "")
            if not name:
                continue
            eid = "npc:" + name
            entities[eid] = npc
            old = self._last_entities.get(eid)
            if old is None or (old.get("x"), old.get("y")) != (npc.get("x"), npc.get("y")):
                await self._event_queue.put(
                    {
                        "event": "EntityMoved",
                        "id": eid,
                        "name": name,
                        "kind": "monster" if npc.get("monster") else "npc",
                        "position": [npc.get("x"), npc.get("y")],
                    }
                )
        self._last_entities = entities

    def stop(self) -> None:
        self._running = False


def _clock_text(value: int) -> str:
    value = int(value or 0)
    return f"{value // 100:02d}:{value % 100:02d}"


def _weekday_number(name: str) -> int:
    return {"Mon": 1, "Tue": 2, "Wed": 3, "Thu": 4, "Fri": 5, "Sat": 6, "Sun": 7}.get(
        str(name or "")[:3], 1
    )


def _weather_text(game: Dict[str, Any]) -> str:
    if game.get("raining"):
        return "雨天"
    if game.get("snowing"):
        return "雪天"
    return "晴天"


class BridgeRunner:
    """在后台线程里跑 bridge 的 asyncio 循环，供同步主程序使用。"""

    def __init__(self, bridge: SMAPIEventBridge) -> None:
        self.bridge = bridge
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, name="stardew-bridge", daemon=True)
        self._tasks: List[Any] = []

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def start(self) -> None:
        if self.thread.is_alive():
            return
        self.thread.start()
        self._tasks.append(self._spawn(self.bridge.dispatch_loop()))
        self._tasks.append(self._spawn(self.bridge.poll_forever()))

    def _spawn(self, coro: Awaitable[Any]) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def submit(self, coro: Awaitable[Any]) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def stop(self) -> None:
        self.bridge.stop()
        for task in self._tasks:
            try:
                task.cancel()
            except Exception:
                pass
        time.sleep(0.05)
        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
        except Exception:
            pass
        self.thread.join(timeout=2.0)
