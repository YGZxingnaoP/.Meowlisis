"""界面 mixin：对白批量推进、复杂界面决策、卡死强清与上下文留档。"""
from __future__ import annotations

import concurrent.futures
import json
import re
import time
from typing import Any, Dict, List

from ..rest_client import StardewRestError

from .ctl_base import COMPLEX_UI_TOOLS, UI_TOOL_ALIASES

UI_LLM_TIMEOUT_SEC = 45.0
UI_DECISION_TIMEOUT_SEC = 15.0

# C# DescribeMenu() 面向旧 MCP 工具的提示尾注：存入历史摘要时剥离，
# 避免主宏规划 LLM 看到“用 dialogue 推进 / 用 skip_event 跳过 / 用 close_menu 关闭”后误把它们当 capability 调用。
_UI_CMD_HINT_RE = re.compile(
    r"正在播放剧情/节日事件(?:（可以用\s*skip_event\s*跳过）)?。剧情中出现对话时用\s*dialogue\s*推进。"
    r"|（用\s*dialogue\s*不带参数继续/关闭对话）"
    r"|选项（用\s*dialogue\s*并传\s*choice\s*序号回答）："
    r"|（读完用\s*close_menu\s*关闭(?:，[^）]*)?）"
    r"|如果不需要，用\s*close_menu\s*关闭。"
    r"|可点击的元素（menu_click\s*传序号）："
    r"|用\s*buy\s*购买、sell\s*出售、close_menu\s*离开。"
    r"|不用点这里，直接用\s*crack_geodes\s*砸[^。\n]*；不砸就\s*close_menu。"
    r"|：用\s*set_name\s*传一个名字"
    r"|（用\s*choose_profession，left\s*或\s*right）"
)


def _clean_ui_history_text(raw: Any) -> str:
    text = _UI_CMD_HINT_RE.sub("", str(raw or ""))
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return "\n".join(lines)

class ControlUIMixin:
    def _handle_ui(self, menu: Dict[str, Any], meta: Dict[str, Any]) -> Dict[str, Any]:
        """处理当前游戏界面：优先交主 LLM 决策。"""
        ui_type = str(menu.get("type") or "")
        # 联机「等所有人就绪」对话框：绝对不能交给主 LLM，更不能 close_menu
        # （关掉会把人从床上/节日里踢出来，取消全队就绪）。只更新状态文案，静待跨天或全员进入。
        if ui_type == "ReadyCheckDialog":
            ready = (meta.get("multiplayer") or {}).get("ready_check") or {}
            hint = str(ready.get("hint") or "正在等其他玩家准备好")
            self.live_context.current_activity = "正在等待队友就绪：" + hint[:90]
            self._ui_wait_count = 0
            return {"ui": ui_type, "waiting": True, "reason": "mp_ready_check", "hint": hint}
        seq = int(menu.get("menu_seq") or 0)
        self.live_context.current_activity = f"正在处理界面：{ui_type}"
        if ui_type == "Dialogue":
            text = _clean_ui_history_text(menu.get("text"))
            if text:
                self._dialogue_transcript = list(getattr(self, "_dialogue_transcript", []))[-80:]
                if not self._dialogue_transcript or self._dialogue_transcript[-1] != text:
                    self._dialogue_transcript.append(text)
                self._last_dialogue = text
        self._last_ui = {
            "type": ui_type,
            "text": _clean_ui_history_text(menu.get("text"))[:8000],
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
        auto = self._auto_close_notice(menu, ui_type, seq)
        if auto is not None:
            return auto
        if self.llm_chat_fn is None:
            raise RuntimeError("界面需要主 LLM 决策但没有主 LLM：禁止本地代选/代关")

        if ui_type == "Dialogue" and not menu.get("is_question") and not menu.get("options"):
            menu, transcript = self._collect_dialogue(menu)
            self._dialogue_transcript = list(transcript)[-80:]
            ui_type = str(menu.get("type") or "")
            if not ui_type:
                self._ui_seq_done = seq
                if isinstance(self._last_ui, dict):
                    self._last_ui["cleared"] = True
                if not self.macro_queue:
                    self._ui_replan_reason = "对话读完后需要重新决策（内容已进 last_dialogue/transcript）"
                return {"ui": "Dialogue", "closed": True, "transcript": transcript}
            if not menu.get("is_question") and not menu.get("options"):
                self._ui_seq_done = int(menu.get("menu_seq") or seq)
                return {"ui": ui_type, "waiting": True, "reason": "story_collected",
                        "transcript": transcript}
            seq = int(menu.get("menu_seq") or seq)

        actions = self._decide_ui(menu, ui_type)
        if not actions:
            escaped = self._force_escape_ui(menu, ui_type, seq)
            if escaped is not None:
                return escaped
            self.last_error = f"界面 {ui_type} 未能从主 LLM 得到可执行动作，保留现场"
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
            text = _clean_ui_history_text(cur.get("text"))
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
            result_text = _clean_ui_history_text(ack.get("result"))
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
            "text": _clean_ui_history_text(menu.get("text"))[:4000],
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
            except Exception as exc:
                self.last_error = f"记录 ui_stuck 失败：{type(exc).__name__}: {exc}"
        actions = self._decide_ui(menu, ui_type, last_chance=True)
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
        self._ui_wait_count = 0
        return {"ui": ui_type, "stuck": True, "reason": "menu_stuck_no_safe_action",
                "last_ui": self._last_ui}

    def _auto_close_notice(self, menu: Dict[str, Any], ui_type: str, seq: int):
        is_shipping = ui_type == "ShippingMenu"
        is_plain_level = (ui_type == "LevelUpMenu" and not menu.get("is_profession_chooser")
                          and not menu.get("choices"))
        is_plain_letter = ui_type == "LetterViewerMenu" and not menu.get("options")
        if not (is_shipping or is_plain_level or is_plain_letter):
            return None
        note = _clean_ui_history_text(menu.get("text"))
        letter = menu.get("letter") or {}
        if is_plain_letter and isinstance(letter, dict) and letter.get("body"):
            note = _clean_ui_history_text(letter.get("body"))
        if note:
            self._last_dialogue = note[:2000]
            if self.memory is not None:
                try:
                    self.memory.add_event("ui_notice", f"{ui_type}：{note[:100]}", importance=1,
                                          clock=self.live_context.clock, location=self.live_context.location)
                except Exception:
                    pass
        try:
            ack = self.rest.command("close_menu", {}, timeout=60.0)
        except StardewRestError as exc:
            return {"ui": ui_type, "auto_closed": False, "error": str(exc)}
        if ack.get("ok") and isinstance(self._last_ui, dict):
            self._last_ui["cleared"] = True
        self._ui_seq_done = seq
        self._ui_last_text = str(menu.get("text") or "")
        return {"ui": ui_type, "auto_closed": bool(ack.get("ok")),
                "result": str(ack.get("result") or "")[:200]}

    # 主 LLM 预算耗尽时允许本地强制关闭的"可安全退出"菜单（不含剧情/需选择的界面）
    _SAFE_ESCAPE_MENUS = frozenset({
        "ShopMenu", "CarpenterMenu", "Billboard", "AnimalQueryMenu", "PurchaseAnimalsMenu",
    })

    def _force_escape_ui(self, menu: Dict[str, Any], ui_type: str, seq: int):
        """LLM 预算耗尽时的脱困兜底。

        菜单不关 → 游戏时钟冻结 → 永不跨天 → start_day 永不触发 → 死锁。
        对可安全退出的非剧情菜单直接 close_menu，并让上层重新规划。
        """
        if ui_type not in self._SAFE_ESCAPE_MENUS:
            return None
        try:
            ack = self.rest.command("close_menu", {}, timeout=60.0)
        except StardewRestError as exc:
            return {"ui": ui_type, "stuck": True, "escape_failed": True,
                    "reason": "llm_budget_exhausted_close_failed", "error": str(exc)}
        if not ack.get("ok"):
            return {"ui": ui_type, "stuck": True, "escape_failed": True,
                    "reason": "llm_budget_exhausted_close_failed",
                    "result": str(ack.get("result") or "")[:200]}
        self._ui_seq_done = seq
        self._ui_last_text = str(menu.get("text") or "")
        self._ui_wait_count = 0
        self.last_error = f"界面 {ui_type} 因主 LLM 预算耗尽被本地强制关闭（脱困）"
        if self.memory is not None:
            try:
                self.memory.add_event("ui_escape", f"{ui_type} 预算耗尽强制关闭", importance=1,
                                      clock=self.live_context.clock, location=self.live_context.location)
            except Exception:
                pass
        return {"ui": ui_type, "auto_closed": True, "escaped": True,
                "reason": "llm_budget_exhausted_force_close"}

    def _decide_ui(self, menu: Dict[str, Any], ui_type: str, last_chance: bool = False) -> List[Dict[str, Any]]:
        """调用主 LLM 决定界面动作，失败返回空并由上层保留现场。"""
        if self.llm_chat_fn is None:
            return []
        if not self._can_ui_llm():
            self.last_error = "主 LLM 日预算已用尽：界面保持原样，不再重试（等预算恢复或由玩家处理）"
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
            "别只逛不买；买够能种一季的数量即可。商店买完/卖完所需物品后，在本次 actions 末尾附带 "
            '{"cmd":"close_menu","args":{}} 直接关店，避免多一轮关闭。\n'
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
        timeout = UI_DECISION_TIMEOUT_SEC if menu.get("type") == "ShippingMenu" else UI_LLM_TIMEOUT_SEC
        approx = (len(system) + len(json.dumps(user, ensure_ascii=False))) // 2
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(self.llm_chat_fn, messages)
            raw = future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            # 失败也要记账：否则同一界面会每 tick 重发一次 45s 请求，永远烧不完
            self.ledger.record_main_llm(approx, 0)
            self.last_error = f"界面决策 LLM 超过 {timeout:.0f}s 硬超时"
            self.audit.record("ui_decision", f"<timeout {timeout}s>", False, ["timeout"], str(menu.get("menu_seq") or ""))
            return []
        except Exception as exc:
            self.ledger.record_main_llm(approx, 0)
            self.last_error = f"界面决策 LLM 失败：{type(exc).__name__}: {exc}"
            self.audit.record("ui_decision", f"<error {exc}>", False, [str(exc)], str(menu.get("menu_seq") or ""))
            return []
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        if not str(raw or "").strip():
            self.last_error = "界面决策 LLM 返回空 content（疑似 reasoning 耗尽）"
            self.audit.record("ui_decision", "", False, ["empty content"], str(menu.get("menu_seq") or ""))
            self.ledger.record_main_llm(approx, 0)
            return []
        self.ledger.record_main_llm(approx, len(str(raw)) // 2)
        try:
            data = json.loads(str(raw).strip())
        except Exception as exc:
            self.last_error = f"界面决策输出不是合法 JSON：{type(exc).__name__}: {exc}"
            self.audit.record("ui_decision", str(raw), False, [str(exc)], str(menu.get("menu_seq") or ""))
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
        invalid: List[str] = []
        for act in raw_actions:
            if not isinstance(act, dict):
                continue
            cmd = UI_TOOL_ALIASES.get(str(act.get("cmd") or "").strip(), str(act.get("cmd") or "").strip())
            if cmd not in COMPLEX_UI_TOOLS and cmd != "open_shop":
                invalid.append(cmd)
                continue
            args = dict(act.get("args") or {})
            if cmd == "dialogue" and menu.get("options"):
                n = len(menu.get("options") or [])
                if "choice" not in args:
                    self.last_error = "界面选择题缺少 choice：拒绝用 0 代选"
                    self.audit.record("ui_decision", str(raw), False, ["missing choice"], str(menu.get("menu_seq") or ""))
                    return []
                try:
                    choice = int(args["choice"])
                except (TypeError, ValueError):
                    self.last_error = f"界面 choice 非法：{args.get('choice')!r}"
                    return []
                if not (0 <= choice < n):
                    self.last_error = f"界面 choice 越界：{choice}（共 {n} 项）"
                    return []
                args["choice"] = choice
            out.append({"cmd": cmd, "args": args})
        if invalid:
            self.last_error = f"主 LLM 给出了未知界面指令，已拒绝执行：{invalid}"
            self.audit.record("ui_decision", str(raw), False, [f"invalid cmd: {invalid}"], str(menu.get("menu_seq") or ""))
        return out