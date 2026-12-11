"""联机聊天分级中断与轻量快回。

- solo：不打断当前长任务，只异步回一句（独立预算，不占宏规划额度）；
- hybrid（默认）：闲聊快回；像“点名/让帮忙/催睡觉/催集合”这种协作指令写进 pending_user_intent，交主 LLM 重规划；
- command：收到聊天立刻中断当前任务交主 LLM，任务结束后由提示词提醒用 mp_say 汇报。

单机存档整体短路；所有 LLM 调用都走独立计数，不消耗 max_llm_calls_per_day。
"""
from __future__ import annotations

import json
import threading
from typing import Any, Dict, List, Optional

from .mp_sync import get_mp_sync, is_auto_server_broadcast

_REQUEST_KEYWORDS = (
    "帮我", "帮忙", "过来", "来一下", "来这", "一起", "集合", "汇合", "等我", "等我一下",
    "睡觉", "睡吧", "睡了", "别走", "别去", "回来", "回屋", "快", "下矿", "浇水", "收一下",
    "接一下", "给我", "借", "带", "送我", "跟着我", "跟紧", "换模式", "听我",
)
_QUESTION_HINTS = ("?", "？", "吗", "呢", "吧", "呀")


class MpDirector:
    """聊天分级 + 快速回复；不做任何游戏动作（动作仍走 capability）。"""

    def __init__(self, cfg: Any, llm_chat_fn: Any = None) -> None:
        self.cfg = cfg
        self.llm_chat_fn = llm_chat_fn
        self.last_note = ""
        self.quick_replies_today = 0
        self._day = ""
        self._quick_thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.cfg, "enabled", True))

    def observe(self, controller, meta: Dict[str, Any]) -> None:
        """每 tick 调用：刷新状态、按模式处理新聊天。异常一律不外抛。"""
        sync = get_mp_sync()
        sync.update(meta)
        if not sync.active or not self.enabled:
            return
        game = (meta.get("game") or {})
        day = f"{game.get('year')}-{game.get('season')}-{game.get('day')}"
        if day != self._day:
            self._day = day
            self.quick_replies_today = 0
        lines = sync.drain_new_chat()
        if not lines:
            return
        # 过滤挂机服务器自动脚本公告（如 !event / !sleep 倒计时），避免误当真人指令打断或对着脚本回话。
        human_lines = [ln for ln in lines if not is_auto_server_broadcast(ln)]
        if not human_lines:
            sync.mark_chat_replied()
            self.last_note = f"忽略挂机服广播：{lines[-1][:80]}"
            return
        text = "\n".join(human_lines)
        self.last_note = text[:400]
        mode = sync.mode
        if mode == "command":
            controller.pending_user_intent = (
                f"队友在游戏聊天里说：{text}。这是“听指挥”模式：先照办，做完用 mp_say 回一句结果"
            )
            return
        if mode == "hybrid" and self._looks_like_request(text):
            controller.pending_user_intent = f"队友在游戏聊天里找你：{text}。先判断要不要放下手里的事"
            return
        self._maybe_quick_reply(controller, human_lines)

    @staticmethod
    def _looks_like_request(text: str) -> bool:
        t = str(text or "").strip()
        if not t:
            return False
        if any(k in t for k in _REQUEST_KEYWORDS):
            return True
        # “某某在吗？”“你睡了吗？”这种点名问句
        return len(t) <= 40 and any(k in t for k in _QUESTION_HINTS) and ("你" in t or "在" in t or "?" in t or "？" in t)

    # ───────────────────────── 轻量快回 ─────────────────────────

    def _maybe_quick_reply(self, controller, lines: List[str]) -> None:
        if not bool(getattr(self.cfg, "quick_chat_reply", True)):
            return
        limit = int(getattr(self.cfg, "max_chat_replies_per_day", 30) or 30)
        if self.quick_replies_today >= limit:
            return
        if getattr(controller, "llm_raw_fn", None) is None:
            return
        with self._lock:
            if self._quick_thread is not None and self._quick_thread.is_alive():
                return
            self._quick_thread = threading.Thread(
                target=self._quick_reply_worker, args=(controller, list(lines)),
                name="stardew-mp-quick-reply", daemon=True,
            )
            self._quick_thread.start()

    def _quick_reply_worker(self, controller, lines: List[str]) -> None:
        try:
            sync = get_mp_sync()
            me = sync.me()
            payload = {
                "me": {"name": me.get("name") or "", "mode": sync.mode,
                       "location": me.get("map") or ""},
                "players": [{"name": p.get("name"), "map": p.get("map")} for p in sync.other_players()],
                "new_chat": lines,
                "recent_chat": list(sync.chat().get("unread") or [])[-10:],
            }
            system = (
                "你在星露谷联机游戏里，队友刚刚在游戏聊天里说话。"
                "用一句自然的中文口头回应（不超过 50 字），可以答应、可以说明自己在忙什么、也可以只是应一声。"
                "不要提 AI、模型、系统、插件；不要输出解释。"
                '只输出 JSON：{"reply":"要说的话"}；不想回就把 reply 留空。'
            )
            messages = [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ]
            raw = controller.llm_raw_fn(messages)
            reply = self._parse_reply(raw)
            if not reply:
                return
            ack = controller.rest.command("say", {"text": reply[:120]}, timeout=30.0)
            if ack.get("ok"):
                self.quick_replies_today += 1
                sync.mark_chat_replied()
                self.last_note = f"快回队友：{reply[:60]}"
                try:
                    controller.ledger.main_llm_calls += 1
                except Exception:
                    pass
        except Exception as exc:  # noqa: BLE001 - 快回失败不能影响游戏
            try:
                controller.last_error = f"联机快回失败：{type(exc).__name__}: {exc}"
            except Exception:
                pass

    @staticmethod
    def _parse_reply(raw: Any) -> str:
        text = str(raw or "").strip()
        if not text:
            return ""
        if text.startswith("```"):
            text = text.strip("`")
            if text.startswith("json"):
                text = text[4:]
        try:
            data = json.loads(text)
        except Exception:
            # 模型偶尔直接说人话：截断到第一行
            return text.splitlines()[0][:120]
        if isinstance(data, dict):
            return str(data.get("reply") or data.get("text") or "").strip()[:120]
        if isinstance(data, str):
            return data.strip()[:120]
        return ""

    def snapshot(self) -> Dict[str, Any]:
        return {
            "quick_replies_today": self.quick_replies_today,
            "last_note": self.last_note,
            "day": self._day,
        }
