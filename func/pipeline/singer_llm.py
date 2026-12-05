# -*- coding: utf-8 -*-
# func/pipeline/singer_llm.py
# meowsinger → LLM 桥接：把内部回复信息以角色身份合成并播报，记录记忆
from func.log.default_log import DefaultLog
from func.pipeline.system_prompt import SystemPromptBridge
from func.pipeline.toolbox_tts import ToolboxTtsBridge
from func.pipeline.llm_ltmem import MeowLLMLtMemBridge
from func.pipeline.short_memory import ShortMemory
from func.config.app_config import AppConfig
from func.meowsinger.narration import SingerNarration


class SingerLLMBridge:
    """meowsinger 内部回复合成：带 user 与完整 system_prompt，以角色身份回答"""

    def __init__(self):
        self.log = DefaultLog().getLogger()

    def send_reply(self, internal_text, uid=""):
        """把内部信息（如"不会唱这首歌"）生成角色口吻回复，播报并记录记忆"""
        if not internal_text or not internal_text.strip():
            return ""
        # 身份标准：必须已有内部编号，缺身份不生成（禁止用「主人」兜底）
        uid = str(uid or "").strip()
        if not uid:
            self.log.error("[SingerLLM] 缺少身份编号，跳过本条回复")
            return ""
        try:
            from func.meowsinger.port import get_singer_llm
            llm = get_singer_llm()
            if llm is None or not llm.client:
                self.log.error("[SingerLLM] meowsinger LLM 不可用")
                return ""
            system_prompt = SystemPromptBridge().get_system_prompt(uid, internal_text)
            from func.meowsinger.config import MeowSingerConfig
            template = MeowSingerConfig().prompt_reply
            if not template:
                return ""
            guide = template.replace("{content}", internal_text.strip())
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": guide},
            ]
            resp = llm.chat(messages)
            content = ""
            if resp and getattr(resp, "choices", None):
                content = (resp.choices[0].message.content or "").strip()
            if not content:
                return ""
            try:
                content = SingerNarration().clean(content)
            except Exception:
                pass
            from func.llm.output import clean_and_split
            cleaned_content, segments = clean_and_split(content)
            if not segments:
                return ""
            import uuid as _uuid
            traceid = str(_uuid.uuid4())
            for i, seg in enumerate(segments):
                chat_status = "end" if i == len(segments) - 1 else ""
                ToolboxTtsBridge().send_to_answer_queue(
                    seg, traceid=traceid, seg_index=i,
                    chat_status=chat_status, source="meowsinger",
                )
            self._record_memory(uid, cleaned_content)
            return content
        except Exception:
            self.log.exception("[SingerLLM] 回复合成异常")
            return ""

    def send_summary(self, lines, uid=""):
        """把唱歌期间汇总的观众消息交给 LLM 统一回复，播报并记录记忆"""
        if not lines or not lines.strip():
            return ""
        # 身份标准：必须已有内部编号，缺身份不生成（禁止用「主人」兜底）
        uid = self._valid_uid(uid)
        if not uid:
            self.log.error("[SingerLLM] 缺少身份编号，跳过唱歌汇总回复")
            return ""
        try:
            from func.meowsinger.port import get_singer_llm
            llm = get_singer_llm()
            if llm is None or not llm.client:
                self.log.error("[SingerLLM] meowsinger LLM 不可用")
                return ""
            system_prompt = SystemPromptBridge().get_system_prompt(uid, lines)
            from func.meowsinger.config import MeowSingerConfig
            template = MeowSingerConfig().prompt_summary
            if not template:
                return ""
            guide = template.replace("{lines}", lines)
            messages = [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": guide},
            ]
            resp = llm.chat(messages)
            content = ""
            if resp and getattr(resp, "choices", None):
                content = (resp.choices[0].message.content or "").strip()
            if not content:
                return ""
            try:
                content = SingerNarration().clean(content)
            except Exception:
                pass
            from func.llm.output import clean_and_split
            cleaned_content, segments = clean_and_split(content)
            if not segments:
                return ""
            import uuid as _uuid
            traceid = str(_uuid.uuid4())
            for i, seg in enumerate(segments):
                chat_status = "end" if i == len(segments) - 1 else ""
                ToolboxTtsBridge().send_to_answer_queue(
                    seg, traceid=traceid, seg_index=i,
                    chat_status=chat_status, source="meowsinger_summary",
                )
            self._record_ai_public(cleaned_content, uid)
            return content
        except Exception:
            self.log.exception("[SingerLLM] 汇总回复合成异常")
            return ""

    @staticmethod
    def _valid_uid(uid):
        uid = str(uid or "").strip()
        if not uid:
            return ""
        try:
            from func.pipeline.id_signup import IdSignupBridge
            return uid if IdSignupBridge.is_internal_uid(uid) else ""
        except Exception:
            return ""

    @staticmethod
    def _record_memory(uid, content):
        try:
            ShortMemory().save({"role": "assistant", "content": content, "type": "singer_thought"},
                               0, trim_mode="rounds")
        except Exception:
            pass
        try:
            bridge = MeowLLMLtMemBridge()
            uid = SingerLLMBridge._valid_uid(uid)
            if uid:
                bridge.record_ai_message(uid, AppConfig().ai_name, content)
            else:
                bridge.record_ltmem_only(AppConfig().ai_name, content)
        except Exception:
            pass

    @staticmethod
    def _record_ai_public(content, uid=""):
        """唱歌汇总：短期 + 长期 + 摘要缓存 + 用户记忆（有 meowid 时）"""
        text = f"【唱歌】{content}"
        try:
            ShortMemory().save({"role": "assistant", "content": text, "type": "singer_thought"},
                               0, trim_mode="rounds")
        except Exception:
            pass
        try:
            bridge = MeowLLMLtMemBridge()
            uid = SingerLLMBridge._valid_uid(uid)
            if uid:
                bridge.record_ai_message(uid, AppConfig().ai_name, text)
            else:
                bridge.record_ltmem_only(AppConfig().ai_name, text)
        except Exception:
            pass
