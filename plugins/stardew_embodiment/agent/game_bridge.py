# -*- coding: utf-8 -*-
"""
GameBridge: 星露谷 SMAPI 本地事件推送客户端（禁止纯视觉，避免高频轮询）
通信机制：
- SMAPI Mod 侧在 MapChanged / EntityMoved / TaskCompleted / DayStarted / CombatAlert 时主动推送 JSON。
- Python 侧通过 asyncio 事件队列订阅消费，无 while True + sleep 轮询。
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Awaitable, Callable, Dict, List, Optional


EventHandler = Callable[[Dict[str, Any]], Awaitable[None]]


class SMAPIEventBridge:
    def __init__(self, ws_url: str = "ws://127.0.0.1:8769/ws/") -> None:
        self.ws_url = ws_url
        self._handlers: Dict[str, List[EventHandler]] = {}
        self._event_queue: asyncio.Queue[Dict[str, Any]] = asyncio.Queue()
        self._running = False
        self._ws = None

    def on(self, event_type: str, handler: EventHandler) -> None:
        self._handlers.setdefault(event_type, []).append(handler)

    async def push_local_event(self, event: Dict[str, Any]) -> None:
        """用于离线测试或内部事件注入，直接触发事件总线。"""
        await self._event_queue.put(event)

    async def dispatch_loop(self) -> None:
        self._running = True
        while self._running:
            event = await self._event_queue.get()
            etype = str(event.get("event") or "unknown")
            for handler in self._handlers.get(etype, []) + self._handlers.get("*", []):
                await handler(event)

    async def connect_smapi_ws(self) -> None:
        """连接本地 SMAPI WebSocket 推送端点；断线时指数退避，不做高频轮询。"""
        try:
            import websockets  # type: ignore
        except ImportError as exc:
            raise RuntimeError("请安装 websockets: pip install websockets") from exc

        backoff = 1.0
        self._running = True
        while self._running:
            try:
                async with websockets.connect(self.ws_url, ping_interval=20) as ws:
                    self._ws = ws
                    backoff = 1.0
                    async for raw in ws:
                        payload = json.loads(raw)
                        await self._event_queue.put(payload)
            except Exception:
                self._ws = None
                await asyncio.sleep(min(backoff, 15.0))
                backoff *= 2.0

    async def send_command(self, command: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """向 SMAPI 下发底层移动/基础输入/其他游戏动作指令。"""
        msg = {"cmd": command, "payload": payload}
        if self._ws is not None:
            await self._ws.send(json.dumps(msg, ensure_ascii=False))
            return {"ok": True, "dispatched": True}
        # 离线模拟回执
        return {"ok": True, "dispatched": False, "simulated_echo": msg}

    def stop(self) -> None:
        self._running = False
