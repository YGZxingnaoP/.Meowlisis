from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .config import ShareConfig


def _extract_json(raw: str) -> Optional[Dict[str, Any]]:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = text.strip("`").strip()
        if text.lower().startswith("json"):
            text = text[4:].strip()
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(text[start:end + 1])
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


class ShareBridge:
    """重大时刻分享桥：只向 LLM 呈报事实并询问是否分享，文字与渠道完全由 LLM 决定。"""

    def __init__(
        self,
        config: ShareConfig,
        ctx: Any = None,
        rest: Any = None,
        llm_chat_fn: Optional[Callable[[List[Dict[str, str]]], str]] = None,
        live_context: Any = None,
        memory: Any = None,
        on_shared: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.cfg = config
        self.ctx = ctx
        self.rest = rest
        self.llm_chat_fn = llm_chat_fn
        self.live_context = live_context
        self.memory = memory
        self.on_shared = on_shared

        self._lock = threading.RLock()
        self._day_stamp = ""
        self._shares_today = 0
        self._last_share_ts = 0.0
        self._last_kind_ts: Dict[str, float] = {}
        self._recent_lines: List[str] = []

    def handle_moment_async(self, moment: Dict[str, Any]) -> bool:
        if not self._can_consider(moment):
            return False
        t = threading.Thread(
            target=self.decide_and_share,
            args=(dict(moment),),
            name="stardew-share",
            daemon=True,
        )
        t.start()
        return True

    def _can_consider(self, moment: Dict[str, Any]) -> bool:
        if not self.cfg.enabled:
            return False
        kind = str(moment.get("kind") or "")
        if not self.cfg.event_enabled(kind):
            return False
        if not self.cfg.available_channels():
            return False
        day = str(moment.get("day_stamp") or "")
        now = time.time()
        urgent = bool(moment.get("urgent"))
        with self._lock:
            if day and day != self._day_stamp:
                self._day_stamp = day
                self._shares_today = 0
            if self._shares_today >= self.cfg.max_per_day:
                return False
            cooldown = float(self.cfg.cooldown_sec)
            effective_cd = min(cooldown, 60.0) if urgent else cooldown
            if self._last_share_ts > 0 and now - self._last_share_ts < effective_cd:
                return False
            last_same = self._last_kind_ts.get(kind, 0.0)
            if last_same > 0 and now - last_same < max(effective_cd, 120.0):
                return False
        return True

    def _call_decision_llm(self, messages: List[Dict[str, str]]) -> str:
        if self.ctx is not None:
            try:
                from func.toolbox.character_voice import TBoxCharacterVoice

                cv = TBoxCharacterVoice()
                uid = str(self.ctx.uid() or "") if callable(getattr(self.ctx, "uid", None)) else ""
                persona = cv.system_prompt(uid, messages[-1].get("content", ""))
                if persona:
                    merged = [
                        {"role": "system", "content": persona + "\n\n" + messages[0]["content"]},
                        messages[1],
                    ]
                else:
                    merged = messages
                out = cv.chat(merged)
                if out and str(out).strip():
                    return str(out).strip()
            except Exception:
                pass
        if callable(self.llm_chat_fn):
            return str(self.llm_chat_fn(messages) or "").strip()
        return ""

    def _build_prompt(self, moment: Dict[str, Any], channels: List[str]) -> List[Dict[str, str]]:
        max_chars = int(self.cfg.max_chars)
        can_shot = bool(self.cfg.qq_with_screenshot and "qq" in channels)
        system = (
            "你正在后台玩《星露谷物语》。程序刚检测到一个值得注意的瞬间，现在向你汇报并询问你【要不要主动分享】。\n"
            "完全由你自主决定：觉得真值得分享/想炫耀/想吐槽就 share=true；觉得小事一桩或不想打扰就 share=false。\n"
            "只输出一个 JSON 对象，不要解释：\n"
            '{"share":true|false,"channels":["voice","qq"],"with_screenshot":true|false,'
            '"voice_text":"给主人语音说的一句话","qq_text":"发到QQ的极简短句"}\n'
            f"规则：\n"
            f"1) channels 只能从 {json.dumps(channels, ensure_ascii=False)} 里选子集，可以只选一个或全选；\n"
            f"2) qq_text 字数必须极少（控制在 {max_chars} 字以内，像真实随手发群的一句短话，不要长篇大论）；\n"
            f"3) voice_text 自然口语一句话（约 15~45 字）；\n"
            f"4) with_screenshot 仅在允许截图（{str(can_shot).lower()}）且你觉得配图更有意思时填 true；\n"
            "5) 所有文案必须由你自己用符合人设的口吻写，避免和最近说过的话雷同。"
        )
        ctx_snap = {}
        if self.live_context is not None:
            ctx_snap = {
                "location": getattr(self.live_context, "location", ""),
                "clock": getattr(self.live_context, "clock", ""),
                "mood": getattr(self.live_context, "current_mood", ""),
                "thought": getattr(self.live_context, "current_thought", ""),
            }
        user = {
            "moment": {
                "kind": moment.get("kind"),
                "fact": moment.get("fact"),
                "location": moment.get("location"),
                "day_stamp": moment.get("day_stamp"),
                "clock": moment.get("clock"),
                "urgent": bool(moment.get("urgent")),
            },
            "state": ctx_snap,
            "available_channels": channels,
            "screenshot_allowed": can_shot,
            "recent_shared_lines": list(self._recent_lines[-5:]),
        }
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(user, ensure_ascii=False)},
        ]

    def decide_and_share(self, moment: Dict[str, Any]) -> Dict[str, Any]:
        if not self._can_consider(moment):
            return {"shared": False, "reason": "filtered_or_cooldown"}
        channels = self.cfg.available_channels()
        try:
            raw = self._call_decision_llm(self._build_prompt(moment, channels))
        except Exception as exc:
            return {"shared": False, "reason": f"llm_error:{exc}"}
        decision = _extract_json(raw)
        if not decision or not bool(decision.get("share")):
            return {"shared": False, "reason": "llm_declined"}

        raw_chs = decision.get("channels")
        chosen = [str(c).strip().lower() for c in (raw_chs if isinstance(raw_chs, list) else channels)
                  if str(c).strip().lower() in channels]
        if not chosen:
            return {"shared": False, "reason": "no_valid_channel"}

        voice_text = str(decision.get("voice_text") or decision.get("qq_text") or "").strip()
        qq_text = str(decision.get("qq_text") or decision.get("voice_text") or "").strip()
        if len(qq_text) > self.cfg.max_chars * 2:
            qq_text = qq_text[: self.cfg.max_chars]

        sent: Dict[str, Any] = {"voice": False, "qq": False, "screenshot": ""}

        if "voice" in chosen and voice_text:
            sent["voice"] = self._send_voice(voice_text, str(moment.get("kind") or ""))

        if "qq" in chosen and qq_text:
            want_shot = bool(decision.get("with_screenshot")) and self.cfg.qq_with_screenshot
            img_path = self._take_screenshot() if want_shot else ""
            if img_path:
                sent["screenshot"] = img_path
            sent["qq"] = self._send_qq(qq_text, img_path)

        if not sent["voice"] and not sent["qq"]:
            return {"shared": False, "reason": "delivery_failed", "detail": sent}

        now = time.time()
        kind = str(moment.get("kind") or "")
        with self._lock:
            self._shares_today += 1
            self._last_share_ts = now
            self._last_kind_ts[kind] = now
            line = qq_text or voice_text
            if line:
                self._recent_lines.append(line)
                del self._recent_lines[:-8]

        if self.memory is not None and getattr(self.memory, "_day_stamp", ""):
            try:
                self.memory.add_event(
                    "share", f"主动分享({kind})：{(qq_text or voice_text)[:80]}",
                    importance=2,
                    clock=str(moment.get("clock") or ""),
                    location=str(moment.get("location") or ""),
                )
            except Exception:
                pass

        record = {
            "shared": True,
            "kind": kind,
            "fact": moment.get("fact"),
            "voice_text": voice_text if sent["voice"] else "",
            "qq_text": qq_text if sent["qq"] else "",
            "screenshot": sent["screenshot"],
            "channels": [c for c in ("voice", "qq") if sent[c]],
        }
        if callable(self.on_shared):
            try:
                self.on_shared(record)
            except Exception:
                pass
        return record

    def _take_screenshot(self) -> str:
        if self.rest is None or not callable(getattr(self.rest, "screenshot", None)):
            return ""
        try:
            return str(self.rest.screenshot() or "").strip()
        except Exception:
            return ""

    def _send_voice(self, text: str, kind: str) -> bool:
        if self.live_context is not None:
            self.live_context.pending_share = text
            self.live_context.pending_share_reason = kind
        if self.ctx is None:
            return False
        try:
            tts = self.ctx.tts() if callable(getattr(self.ctx, "tts", None)) else None
            if tts is not None and callable(getattr(tts, "send_stream", None)):
                tts.send_stream(text, source="toolbox_stardew")
                return True
        except Exception:
            pass
        return False

    def _send_qq(self, text: str, image_path: str = "") -> bool:
        if self.ctx is None or not callable(getattr(self.ctx, "napcat", None)):
            return False
        try:
            nc = self.ctx.napcat()
        except Exception:
            return False
        if nc is None or not getattr(nc, "enabled", True):
            return False
        delivered = False
        for gid in self.cfg.qq_groups:
            try:
                nc.send_group_text(gid, text)
                if image_path:
                    nc.send_group_image(gid, image_path)
                delivered = True
            except Exception:
                continue
        for uid in self.cfg.qq_users:
            try:
                nc.send_private_text(uid, text)
                if image_path:
                    nc.send_private_image(uid, image_path)
                delivered = True
            except Exception:
                continue
        return delivered
