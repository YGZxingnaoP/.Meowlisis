# -*- coding: utf-8 -*-
# func/toolbox/excuse.py
# Toolbox 通用询问链路：AI 有疑问时以角色口吻语音询问用户，阻塞等待文本输入补充需求
# 供 toolbox 下所有模块（napcat / danmaku / minecraft ...）复用

import queue
import threading
from typing import Optional

from func.log.default_log import DefaultLog
from func.tools.singleton_mode import singleton
from func.toolbox.config import TBoxConfig


@singleton
class TBExcuse:
    """通用询问器：语音/文字询问 + 阻塞等待用户文本输入 + 记录到 public_short_memory

    等待的是「文本输入结果」，来源可以是：
    - sensevoice_llm（语音识别后的文本，经 api.py 回调拦截）
    - api 直接收到的文本（/msg、/chat 等 HTTP 接口）
    通过 route_text() 统一拦截，正在等待时消费该文本并返回 True。

    使用方式（供任何 toolbox 模块）：
        reply = TBExcuse().ask("你要把这个文件发给谁？", meowid="主人")
        if reply: ...
    """

    def __init__(self):
        self.log = DefaultLog().getLogger()
        self.config = TBoxConfig()
        # 按 meowid 隔离等待队列，避免多用户语音追问串线
        self._queues = {}
        self._lock = threading.Lock()

    # ==================== 主入口 ====================
    def ask(self, question: str, meowid: str = "", timeout: float = None) -> Optional[str]:
        """以角色口吻语音询问用户，阻塞等待文本回复；返回用户确认文本（超时返回 None）"""
        if not question:
            return None
        timeout = timeout if timeout is not None else self.config.excuse_timeout

        question_text = self._in_character(question, meowid)
        # 记录 assistant 询问
        self._save_memory("assistant", question_text)
        # TTS 语音询问（toolbox_tts）
        self._speak(question_text)

        if not self.config.excuse_enabled:
            self.log.info("[Excuse] 未启用阻塞等待，直接返回")
            return None

        reply = self.wait_text(meowid, timeout)

        if reply:
            self._save_memory("user", str(reply))
        return reply

    def open_wait(self, meowid: str = ""):
        """只注册等待队列、不阻塞：用于「先把窗口打开，再去提问」

        提问本身（生成台词+TTS）有延迟，若等台词念完才注册窗口，
        主人抢在台词之前答的话就会被当成普通消息走掉，窗口随后只能干等超时。
        """
        key = meowid or "default"
        q = queue.Queue()
        with self._lock:
            self._queues[key] = q
        return q

    def take_wait(self, meowid: str = "", timeout: float = None) -> Optional[str]:
        """从已注册的等待队列里阻塞取一条文本（未注册返回 None）"""
        wait_for = float(timeout if timeout is not None else self.config.excuse_timeout)
        key = meowid or "default"
        with self._lock:
            q = self._queues.get(key)
        if q is None:
            self.log.warning("[Excuse] 没有打开的等待窗口，无法取回复")
            return None
        try:
            reply = q.get(timeout=wait_for) if wait_for > 0 else q.get()
        except queue.Empty:
            self.log.warning("[Excuse] 等待用户回复超时")
            return None
        body = str(reply or "").strip()
        return body or None

    def close_wait(self, meowid: str = ""):
        """关闭等待窗口（此后的文本不再被拦截）"""
        key = meowid or "default"
        with self._lock:
            self._queues.pop(key, None)

    def wait_text(self, meowid: str = "", timeout: float = None) -> Optional[str]:
        """注册等待队列并阻塞取一条文本（开窗/取回复/关窗的组合版本）"""
        self.open_wait(meowid)
        try:
            return self.take_wait(meowid, timeout)
        finally:
            self.close_wait(meowid)

    # ==================== 文本拦截入口 ====================
    def route_text(self, text: str, meowid: str = "") -> bool:
        """文本输入统一拦截：若该用户正在等待询问回复，则消费该文本并返回 True（已处理）。
        接入方式：
        - api.py 的 sensevoice 回调、/msg、/chat 端点先调用本方法；
        - 返回 True 则不再走后续 LLM 处理链。
        """
        key = meowid or "default"
        with self._lock:
            q = self._queues.get(key)
        if q is None:
            return False
        if text and text.strip():
            q.put(text.strip())
            return True
        return False

    # 兼容旧命名（sensevoice 场景）
    def route_sensevoice(self, text: str, meowid: str = "") -> bool:
        return self.route_text(text, meowid)

    def is_waiting(self, meowid: str = "") -> bool:
        """判断指定用户（缺省 default）是否正在等待询问回复"""
        key = meowid or "default"
        with self._lock:
            return key in self._queues

    # ==================== 内部 ====================
    def _save_memory(self, role: str, content: str):
        """保存询问/确认到 public_short_memory，type=toolbox_excuse（user/assistant 成对）

        - 按原文保存（不加【】前缀），模块归属靠 type 字段区分；
        - 上限传 0 = 不做自身裁剪：清除交给 short_memory 的挂靠机制，
          跟随「其下方第一条 llm_fast_response」被淘汰时一起删除。
        """
        try:
            from func.pipeline.short_memory import ShortMemory
            ShortMemory().save({
                "role": role,
                "content": str(content or ""),
                "type": "toolbox_excuse",
            }, 0)
        except Exception:
            self.log.exception("[Excuse] 保存短期记忆失败")

    def _speak(self, text: str):
        """通过 toolbox_tts 合成语音（桥接内部自持 LLmState，toolbox 只传文本，分段流式）"""
        try:
            from func.pipeline.toolbox_tts import ToolboxTtsBridge
            ToolboxTtsBridge().send_stream(text, source="toolbox")
        except Exception:
            self.log.exception("[Excuse] TTS 合成失败")

    def _in_character(self, question: str, meowid: str = "") -> str:
        """以角色身份提问：用完整系统提示词，让角色以 AI 方式思考后自然发问。
        - 不是机械改写，而是让 LLM 在完整角色人设（前置词+角色卡+价值观+记忆）约束下，
          把「内部需要询问的信息」转化为角色自己会说的话。
        - 失败回退原文 question。
        """
        try:
            from func.toolbox.get_prompt import TBoxGetPrompt
            system_prompt = TBoxGetPrompt().get_system_prompt(meowid, question) or ""
            llm = self._llm()
            if llm and llm.client:
                resp = llm.chat([
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": (
                        f"你现在需要向用户询问一个信息，内部需求是：{question}\n"
                        f"请以你自己的角色身份，自然、口语化地问出这个问题。注意需要明确问句，让用户知道要回复什么。"
                        f"必须保留内部需求里的具体名字、候选、号码和要用户回复的格式，不要省略或换掉；"
                        f"不要只问一句「是不是X」就把别的候选和回复方式丢掉。"
                    )},
                ])
                if resp and resp.choices:
                    content = (resp.choices[0].message.content or "").strip()
                    if content:
                        return content
        except Exception:
            self.log.exception("[Excuse] 角色口吻提问失败")
        return question

    def _llm(self):
        from func.toolbox.config import TBoxConfig
        cfg = TBoxConfig()
        if cfg.llm_type == "meowllm":
            from func.toolbox.port.meowllm import TBoxMeowLLM
            return TBoxMeowLLM(cfg)
        if cfg.llm_type == "gemini":
            from func.toolbox.port.gemini import TBoxGeminiLLM
            return TBoxGeminiLLM(cfg)
        if cfg.llm_type == "aliyun":
            from func.toolbox.port.aliyun import TBoxAliyunLLM
            return TBoxAliyunLLM(cfg)
        from func.toolbox.port.deepseek import TBoxDeepSeekLLM
        return TBoxDeepSeekLLM(cfg)
