# -*- coding: utf-8 -*-
"""界面 mixin：对白批量推进、复杂界面决策、卡死强清与上下文留档。"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List

from ..rest_client import StardewRestError

from .ctl_base import COMPLEX_UI_TOOLS, UI_TOOL_ALIASES


class ControlUIMixin:
    def _handle_ui(self, menu: Dict[str, Any], meta: Dict[str, Any]) -> Dict[str, Any]:
        ui_type = str(menu.get("type") or "")
        seq = int(menu.get("menu_seq") or 0)
        self.live_context.current_activity = f"正在处理界面：{ui_type}"
        if ui_type == "Dialogue":
            text = str(menu.get("text") or "")
            if text:
                self._dialogue_transcript = list(getattr(self, "_dialogue_transcript", []))[-80:]
                if not self._dialogue_transcript or self._dialogue_transcript[-1] != text:
                    self._dialogue_transcript.append(text)
                self._last_dialogue = text
        # 每个界面先留全文：菜单关闭后 last_ui 仍能让 LLM 看到交易/信件/新内容原文。
        self._last_ui = {
            "type": ui_type,
            "text": str(menu.get("text") or "")[:8000],
            "options": list(menu.get("options") or [])[:32],
            "last_actions": list(getattr(self, "_last_ui_actions", []))[-3:],
            "cleared": False,
        }
        if seq and seq == getattr(self, "_ui_seq_done", 0) \
                and str(menu.get("text") or "") == getattr(self, "_ui_last_text", ""):
            self._ui_wait_count = getattr(self, "_ui_wait_count", 0) + 1
            if self._ui_wait_count >= 3:
                return self._record_stuck_context(menu, ui_type, seq)
            return {"ui": ui_type, "waiting": True, "reason": "same_menu_seq"}
        self._ui_wait_count = 0
        if self.llm_chat_fn is None:
            return {"ui": ui_type, "escalated": False, "reason": "无主 LLM，界面挂起"}

        # 无选项剧情：本地只“翻页收集全文”，不做选择、不关闭；有选项立即交 LLM。
        if ui_type == "Dialogue" and not menu.get("is_question") and not menu.get("options"):
            menu, transcript = self._collect_dialogue(menu)
            self._dialogue_transcript = list(transcript)[-80:]
            ui_type = str(menu.get("type") or "")
            if not ui_type:
                self._ui_seq_done = seq
                self._ui_replan_reason = "对话读完后需要重新决策（内容已进 last_dialogue/transcript）"
                return {"ui": "Dialogue", "closed": True, "transcript": transcript}
            if not menu.get("is_question") and not menu.get("options"):
                self._ui_seq_done = int(menu.get("menu_seq") or seq)
                return {"ui": ui_type, "waiting": True, "reason": "story_collected",
                        "transcript": transcript}
            seq = int(menu.get("menu_seq") or seq)

        actions = self._decide_ui(menu, ui_type)
        if not actions:
            # ShippingMenu 只有确认（没有选择），LLM 超时/空输出时允许安全确认；
            # 其它菜单仍保留现场，不自动选 0/关闭。
            if ui_type == "ShippingMenu":
                try:
                    ack = self.rest.command("close_menu", {}, timeout=60.0)
                except StardewRestError as exc:
                    return {"ui": ui_type, "error": str(exc)}
                return {"ui": ui_type, "action": "close_menu", "ack": ack,
                        "menu_text": str(menu.get("text") or "")[:4000]}
            return {"ui": ui_type, "error": "LLM 没有给出可执行动作，界面保持原样",
                    "menu_text": str(menu.get("text") or "")[:4000],
                    "options": list(menu.get("options") or [])[:12]}
        out: Dict[str, Any] = {"ui": ui_type, "actions": []}
        for act in actions[:3]:
            cmd = str(act.get("cmd") or "").strip()
            args = dict(act.get("args") or {})
            if not cmd:
                continue
            try:
                ack = self.rest.command(cmd, args, timeout=120.0)
            except StardewRestError as exc:
                out["error"] = str(exc)
                break
            out["actions"].append({"cmd": cmd, "args": args, "ok": bool(ack.get("ok")),
                                   "result": str(ack.get("result") or "")[:300],
                                   "fallback": bool(act.get("fallback"))})
            if ack.get("ok"):
                self.ledger.local_primitives += 1
            if cmd in ("close_menu", "leave_festival", "skip_event"):
                break
        self._ui_seq_done = seq
        self._ui_last_text = str(menu.get("text") or "")
        self._last_ui_actions = list(out.get("actions") or [])
        self._last_ui["last_actions"] = self._last_ui_actions
        return out

    def _collect_dialogue(self, menu: Dict[str, Any], max_pages: int = 60):
        """只翻页并收集全文，不选选项、不 close_menu；选择题/关闭就停。"""
        transcript: List[str] = []
        seen = set()
        cur = menu
        for _ in range(max(1, int(max_pages))):
            text = str(cur.get("text") or "").strip()
            if text and text not in seen:
                transcript.append(text)
                seen.add(text)
            if cur.get("options"):
                break
            if not cur.get("type"):
                break
            try:
                ack = self.rest.command("dialogue", {}, timeout=60.0)
            except StardewRestError:
                break
            if not ack.get("ok"):
                break
            result_text = str(ack.get("result") or "").strip()
            if result_text and result_text not in seen and not result_text.startswith(("已", "对话")):
                transcript.append(result_text)
                seen.add(result_text)
            time.sleep(0.15)
            try:
                cur = (self.rest.state().get("meta") or {}).get("menu") or {}
            except StardewRestError:
                cur = {}
            if not cur.get("type"):
                break
        if transcript:
            self._last_dialogue = transcript[-1]
            self._dialogue_transcript = transcript[-80:]
        return cur, transcript

    def _record_stuck_context(self, menu: Dict[str, Any], ui_type: str, seq: int) -> Dict[str, Any]:
        """界面卡住时：先把完整内容/上次动作记下来，再给 LLM 最后一次机会。"""
        self._last_ui = {
            "type": ui_type,
            "text": str(menu.get("text") or "")[:4000],
            "options": list(menu.get("options") or [])[:32],
            "last_actions": list(getattr(self, "_last_ui_actions", []))[-3:],
            "cleared": False,
        }
        if self.memory is not None:
            try:
                self.memory.add_event(
                    "ui_stuck",
                    f"界面 {ui_type} 卡住：{str(menu.get('text') or '')[:80]}；选项 {'/'.join(map(str, (menu.get('options') or [])[:4]))}",
                    importance=2, clock=self.live_context.clock, location=self.live_context.location,
                )
            except Exception:  # noqa: BLE001
                pass
        # 最后一次：把失败动作和完整内容一起给 LLM，要求 close_menu 或可执行动作
        try:
            actions = self._decide_ui(menu, ui_type, last_chance=True)
        except Exception:  # noqa: BLE001
            actions = []
        for act in actions[:3]:
            cmd = str(act.get("cmd") or "").strip()
            args = dict(act.get("args") or {})
            if not cmd:
                continue
            try:
                ack = self.rest.command(cmd, args, timeout=120.0)
            except StardewRestError:
                continue
            if ack.get("ok"):
                self._last_ui["cleared"] = True
                self._last_ui["last_actions"] = [{"cmd": cmd, "args": args, "ok": True}]
                self._ui_seq_done = seq
                self._ui_last_text = str(menu.get("text") or "")
                self._ui_wait_count = 0
                return {"ui": ui_type, "actions": [{"cmd": cmd, "args": args, "ok": True, "last_chance": True}]}
        # 不再 force_clear：界面卡住就保留现场，把完整内容/失败动作交给上层。
        self._ui_wait_count = 0
        return {"ui": ui_type, "stuck": True, "reason": "menu_stuck_no_safe_action",
                "last_ui": self._last_ui}

    def _decide_ui(self, menu: Dict[str, Any], ui_type: str, last_chance: bool = False) -> List[Dict[str, Any]]:
        if self.llm_chat_fn is None or not self._can_main_llm():
            return []
        state = self._state_brief()
        ui_state = {k: state.get(k) for k in (
            "game_day", "game_clock", "location", "energy", "health", "money",
            "inventory", "seeds", "free_slots", "farm", "notes", "last_dialogue")}
        ui_state["user_goal"] = getattr(self, "_sticky_user_goal", "")
        menu_view = {
            "type": ui_type,
            "menu_class": menu.get("menu_class") or "",
            "text": str(menu.get("text") or "")[:8000],
            "options": list(menu.get("options") or [])[:32],
            "option_details": list(menu.get("option_details") or [])[:32],
            "is_question": bool(menu.get("is_question")),
            "is_profession_chooser": bool(menu.get("is_profession_chooser")),
            "choices": list(menu.get("choices") or [])[:6],
            "elements": list(menu.get("elements") or [])[:16],
            "shop": menu.get("shop") or None,
            "naming": menu.get("naming") or None,
            "letter": menu.get("letter") or None,
        }
        system = (
            "你在星露谷的界面里做操作决策。只输出 JSON：\n"
            '{"thought":"一句","actions":[{"cmd":"...","args":{...}}]}\n'
            "可用 cmd 与 args：\n"
            "- dialogue: {choice?: 选项下标}；有 options 的选择题必须选一个，下标从 0 开始。\n"
            "- menu_click: {index}；配合 elements 的 index。\n"
            "- close_menu: {}；不确定或只是读信件/结算时用。\n"
            "- set_name: {name}；给宠物/孩子起名，1~12 字。\n"
            "- choose_profession: {side:\"left\"|\"right\"}；职业选择。\n"
            "- buy: {item, count}；item 用 shop.items 里的 name 或 index。\n"
            "- sell: {item, count}；只卖背包里确实有的东西。\n"
            "- open_shop: {}；只有在人已到柜台时用。\n"
            "用户目标优先：如果 state.user_goal 提到种子/农场/种地，商店里优先买当季种子，"
            "别只逛不买；买够能种一季的数量即可。\n"
            "规则：最多 3 个动作；按界面正文/选项/商品内容决定，不要选和内容无关的选项；"
            "Dialogue 每一页的正文都要看；无选项也要由你决定继续/结束，不能当背景跳过；"
            "不确定就 close_menu；不要解释 JSON。"
            + ("这是最后机会：上次动作失败了，界面还没关；必须给出能执行的动作或 close_menu，"
               "不要重复上次失败的动作。" if last_chance else "")
        )
        user = {"state": ui_state, "menu": menu_view,
                "transcript": list(getattr(self, "_dialogue_transcript", []))[-80:]}
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": json.dumps(user, ensure_ascii=False)}]
        try:
            raw = self.llm_chat_fn(messages)
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"界面决策 LLM 失败：{exc}"
            return []
        approx = (len(system) + len(json.dumps(user, ensure_ascii=False))) // 2
        self.ledger.record_main_llm(approx, max(1, len(str(raw or "")) // 2))
        try:
            data = json.loads(str(raw or "").strip())
        except Exception:
            return []
        if not isinstance(data, dict):
            return []
        raw_actions = data.get("actions")
        if raw_actions is None and data.get("cmd"):
            raw_actions = [{"cmd": data.get("cmd"), "args": data.get("args") or {}}]
        if raw_actions is None and isinstance(data.get("complex_action"), dict):
            raw_actions = [data["complex_action"]]
        if not isinstance(raw_actions, list):
            return []
        out: List[Dict[str, Any]] = []
        for act in raw_actions:
            if not isinstance(act, dict):
                continue
            cmd = UI_TOOL_ALIASES.get(str(act.get("cmd") or "").strip(), str(act.get("cmd") or "").strip())
            if cmd not in COMPLEX_UI_TOOLS and cmd != "open_shop":
                continue
            args = dict(act.get("args") or {})
            if cmd == "dialogue" and menu.get("options"):
                try:
                    choice = int(args.get("choice") or 0)
                except (TypeError, ValueError):
                    choice = 0
                n = len(menu.get("options") or [])
                args["choice"] = max(0, min(choice, max(0, n - 1)))
            out.append({"cmd": cmd, "args": args})
        return out