# -*- coding: utf-8 -*-
# func/llm/llm_core.py
# LLM 编排入口 + 队列调度

from threading import Thread
from concurrent.futures import ThreadPoolExecutor
import threading

from func.log.default_log import DefaultLog
from func.tools.singleton_mode import singleton
from func.llm.state import LLmState
from func.config.app_config import AppConfig

from func.llm.config import LLMConfig
# δ-mem 的「谁能用记忆」策略，属于用户身份层（与平台无关），沿用旧名 memory_options
from func.catbrain.UserMemory.identity import dmem_owner as memory_options
from func.llm.port.deepseek import DeepSeekLLM
from func.llm.port.aliyun import AliyunLLM
from func.llm.message_get import MessageGet
from func.llm.prompt_get import PromptGet
from func.llm.message_builder import MessageBuilder
from func.llm.output import Output
from func.llm.emotion_controller import EmotionController
from func.pipeline.llm_ltmem import MeowLLMLtMemBridge
from func.pipeline.short_memory import ShortMemory

# 前置判定（破甲审查 / 回忆判定 / 话题判定）全部丢后台，主回复不等它们：
# 判定结果按轮次单调落地，从下一轮开始生效，各自有 8 秒网络超时兜底。

# 跨消息复用的判定线程池：不能每轮新建，否则超时未完成的任务会卡住线程池关闭
_PRE_JUDGE_POOL = None
_PRE_JUDGE_POOL_LOCK = threading.Lock()


def _pre_judge_pool() -> ThreadPoolExecutor:
    global _PRE_JUDGE_POOL
    with _PRE_JUDGE_POOL_LOCK:
        if _PRE_JUDGE_POOL is None:
            _PRE_JUDGE_POOL = ThreadPoolExecutor(max_workers=6, thread_name_prefix="llm-pre")
    return _PRE_JUDGE_POOL


class _PreJudgeState:
    """前置判定的跨轮状态：按轮次单调生效，失败不覆盖，结论跨轮保留。

    - 本轮限时内完成 → 立即写入，并被本轮使用；
    - 没完成 / 失败 → 不写入，本轮沿用上一次的有效结论，下一轮继续可用；
    - 迟到的结论带自己的轮次号，只被更新的轮次覆盖，不会反过来盖掉新一轮。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._seq = 0
        self._turn = {"rule": 0, "recall": 0, "topic": 0}
        self._value = {"rule": False, "recall": {}, "topic": ""}

    def begin_turn(self) -> int:
        """领取本轮轮次号"""
        with self._lock:
            self._seq += 1
            return self._seq

    def update(self, kind: str, turn: int, value) -> None:
        """写入结论：只有更新的轮次才能覆盖"""
        with self._lock:
            if turn > self._turn[kind]:
                self._turn[kind] = turn
                self._value[kind] = value

    def snapshot(self):
        """取当前有效结论（可能来自本轮，也可能来自上一轮）"""
        with self._lock:
            recall = self._value["recall"]
            recall = dict(recall) if isinstance(recall, dict) else {}
            return self._value["rule"], recall, self._value["topic"]


_PRE_JUDGE_STATE = _PreJudgeState()


@singleton
class LLmCore:
    """LLM 核心编排：接收消息、构建上下文、调用模型、流式输出、表情控制"""

    def __init__(self):
        self.log = DefaultLog().getLogger()
        self.config = LLMConfig()
        self.llmData = LLmState()

        # 选择流式 LLM 客户端
        self.llm = self._create_llm()

        # 输入清洗、提示词获取、短期记忆（持久复用）
        self.message_get = MessageGet(self.config)
        self.prompt_get = PromptGet()
        self.message_builder = MessageBuilder(self.config.short_term_rounds)

        # 长期记忆桥接（记录用户消息与 AI 回复）
        self.ltmem = MeowLLMLtMemBridge()

        # 导演模块宿主接线：主链路是否忙 / 导演进入退出时归档内存短期记忆
        try:
            from func.pipeline.llm_director import LLMDirectorBridge
            LLMDirectorBridge().register_host(
                is_busy=self._main_busy,
                flush_history=self.message_builder.flush_all,
            )
        except Exception:
            self.log.exception("注册导演宿主回调失败")

    def _create_llm(self):
        """根据配置创建流式 LLM 客户端"""
        if self.config.local_llm_type == "meowllm":
            from func.llm.port.meowllm import MeowLLMLLM
            return MeowLLMLLM(self.config)
        if self.config.local_llm_type == "gemini":
            from func.llm.port.gemini import GeminiLLM
            return GeminiLLM(self.config)
        if self.config.local_llm_type == "aliyun":
            return AliyunLLM(self.config)
        else:
            if self.config.local_llm_type != "deepseek":
                self.log.warning(f"未知 LLM 类型 {self.config.local_llm_type}，默认使用 deepseek")
            return DeepSeekLLM(self.config)

    def rebuild_llm(self):
        """配置热重载：按最新 llm 配置重建流式客户端与派生对象。

        - 端口对象在 __init__ 里把 api_key / model / 温度等拷成了属性，必须重建；
        - 旧 client 延迟关闭：正在跑的流式回复还握着它，立即 close 会掐断；
        - pipeline 桥接层（llm_timer / llm_tts / prompt 等）不持有 llm 引用，无需通知。
        """
        from func.llm.port import close_port_later
        old = getattr(self, "llm", None)
        self.llm = self._create_llm()
        if old is not None and old is not self.llm:
            close_port_later(old)
        try:
            self.message_get.set_rules(self.config.message_replace_rules)
        except Exception:
            pass
        try:
            self.message_builder.set_max_rounds(self.config.short_term_rounds)
        except Exception:
            pass

    def _main_busy(self) -> bool:
        """主链路是否正在处理消息（供导演模块判断能否接管用户回合）"""
        try:
            return (not self.llmData.is_ai_ready) or (not self.llmData.QuestionList.empty())
        except Exception:
            return True

    def msg_deal(self, traceid: str, text: str, uid: str, source: str = "llm",
                 preamble_text: str = "", multi_user: bool = False,
                 memory_config: dict = None):
        """外部消息入口：正则清洗后放入问题队列

        :param source: 来源标记（llm / danmaku），danmaku 走弹幕专用提示词
        :param preamble_text: 朗读前置段（弹幕朗读），回复前先送 TTS 朗读
        :param multi_user: 是否多用户弹幕（后置词用「挑选一些回复」）
        :param memory_config: 弹幕专属记忆配置（仅弹幕传，与其它模块隔离）
        """
        cleaned = self.message_get.clean(text)
        if not cleaned:
            return
        # 静默状态：只记用户消息，不生成回复
        from func.pipeline.silence_state import SilenceState
        if SilenceState().muted:
            self._record_silent(cleaned, uid, source, memory_config)
            return
        # 正在生成时来了用户输入（语音说完/打字发送）：先掐掉上一轮，别让人等它想完
        # 只对「人的输入」生效：弹幕/工具回灌各自有节流，不该把正在说的回答打断
        if source in ("voice", "api", "phone", "llm") and not self.llmData.is_ai_ready:
            self.abort_current(f"新消息到达(source={source})")
        llm_json = {
            "traceid": traceid,
            "prompt": cleaned,
            "uid": uid,
            "source": source,
            "preamble_text": preamble_text,
            "multi_user": multi_user,
            "memory_config": memory_config,
        }
        self.llmData.QuestionList.put(llm_json)
        # 通知主动回复模块：llm 收到用户消息
        from func.pipeline.llm_timer import LLMTimerBridge
        LLMTimerBridge().notify_user_message()
        self.log.info(f"[{traceid}] 消息入队: {cleaned}")

    def _record_silent(self, text: str, uid: str, source: str = "llm",
                       memory_config: dict = None):
        """静默期间：仅记录用户消息（短期+长期+用户档案），不生成回复、不更新情绪。

        与 _ai_response 的记忆写入规则对齐：弹幕走弹幕记忆配置，其余走主链路记忆。
        """
        try:
            is_danmaku = (source == "danmaku")
            mc = memory_config or {}
            if is_danmaku:
                # 弹幕：长期记忆开关控制是否写长期+摘要+用户档案
                if mc.get("record_ltmem", True):
                    self.ltmem.record_user_message(uid, text)
                else:
                    self.ltmem.record_user_profile(uid, text)
                # 弹幕短期记忆（独立 type，按条裁剪）
                short_type = mc.get("short_type", "danmaku_response")
                short_mode = mc.get("short_mode", "items")
                short_limit = int(mc.get("short_limit", self.config.short_term_rounds))
                from func.pipeline.short_memory import ShortMemory
                ShortMemory().save(
                    {"role": "user", "content": text, "type": short_type},
                    short_limit, trim_mode=short_mode,
                )
            else:
                # 非弹幕：长期记忆/摘要/用户档案 + 短期记忆（other_talks 直写 JSON）
                self.ltmem.record_user_message(uid, text)
                from func.pipeline.short_memory import ShortMemory
                formatted = self.message_builder.format_user_content(uid, text)
                ShortMemory().save(
                    {"role": "user", "content": formatted, "type": "other_talks"},
                    50, trim_mode="items",
                )
            self.log.info(f"[静默] 已记录用户消息（不回复）: {text[:30]}")
        except Exception:
            self.log.exception("静默记录用户消息异常")

    def abort_current(self, reason: str = "用户开口"):
        """用户开口/新消息：让正在生成的这一轮立刻收手（不写记忆、不播报）"""
        from func.pipeline.speech_interrupt import SpeechInterruptBridge
        return SpeechInterruptBridge().bump(reason)

    def _discard_output(self):
        """打断后清掉已排队的 TTS 段（这部分内容不再播报）"""
        try:
            from func.pipeline.toolbox_tts import ToolboxTtsBridge
            ToolboxTtsBridge().interrupt()
        except Exception:
            self.log.exception("打断后清理 TTS 队列失败")

    def check_answer(self):
        """定时轮询：从问题队列取消息并异步处理"""
        if not self.llmData.QuestionList.empty() and self.llmData.is_ai_ready:
            self.llmData.is_ai_ready = False
            Thread(target=self._ai_response_safe).start()

    def _ai_response_safe(self):
        """安全包装处理，异常时恢复就绪状态"""
        try:
            self._ai_response()
        except Exception:
            self.log.exception("【ai_response】异常：")
            self.llmData.is_ai_ready = True

    def _judge_rule(self, uid: str, prompt: str, hist: list, turn: int):
        """破甲审查：只回结论、不写桥接；拿到结果才写入跨轮状态"""
        try:
            from func.catbrain.rules_break.rules_break import TBRulesBreak
            value = bool(TBRulesBreak().check_msg(uid, prompt, hist))
        except Exception:
            self.log.exception("主线程破甲审查异常")
            return
        _PRE_JUDGE_STATE.update("rule", turn, value)

    def _judge_recall(self, prompt: str, display_name: str, turn: int):
        """回忆判定：None 表示这次没拿到结论，不覆盖上一次"""
        try:
            value = self.prompt_get.prepare_recall(prompt, display_name)
        except Exception:
            self.log.exception("回忆判定异常")
            return
        if value is not None:
            _PRE_JUDGE_STATE.update("recall", turn, value)

    def _judge_topic(self, turn: int):
        """话题判定：空结果不覆盖上一次"""
        try:
            value = self.prompt_get.prepare_topic()
        except Exception:
            self.log.exception("话题判定异常")
            return
        if value:
            _PRE_JUDGE_STATE.update("topic", turn, value)

    def _ai_response(self):
        """核心处理流程：取消息 → 记录长期记忆 → 流式生成正文 → 后置情绪/性格工具更新 → 输出"""
        question_data = self.llmData.QuestionList.get()
        traceid = question_data["traceid"]
        prompt = question_data["prompt"]
        uid = str(question_data.get("uid") or "")
        if not uid:
            # 身份标准：内部编号必须由入口解析好。缺失属编程错误 → 明确失败，禁止用占位符兜底
            self.log.error(f"[{traceid}] 消息缺少身份编号(uid)，丢弃不回复")
            self.llmData.is_ai_ready = True
            return
        source = question_data.get("source", "llm")
        # 本轮生成代际：用户开口/新消息会 bump，看到变了就收手
        abort_token = self.llmData.abort_token()
        # 展示名：唯一规则（display_name），禁止在本处再写 nickname_of(x) or x
        from func.pipeline.id_signup import display_name
        display_name = display_name(uid)
        preamble_text = question_data.get("preamble_text", "") or ""
        multi_user = bool(question_data.get("multi_user", False))

        # 弹幕专属记忆配置（仅弹幕传，其它模块完全隔离，不影响现有逻辑）
        mc = question_data.get("memory_config") or {}
        is_danmaku = (source == "danmaku")
        record_ltmem = bool(mc.get("record_ltmem", True))
        assistant_only = bool(mc.get("assistant_only", False))
        short_type = mc.get("short_type", "llm_fast_response")
        short_mode = mc.get("short_mode", "rounds")
        short_limit = int(mc.get("short_limit", self.config.short_term_rounds))

        # ===== 用户侧记忆（长期记忆 / 用户记忆） =====
        if is_danmaku:
            if not assistant_only:
                if record_ltmem:
                    self.ltmem.record_user_message(uid, prompt)   # 长期+摘要+用户记忆
                else:
                    self.ltmem.record_user_profile(uid, prompt)   # 仅用户记忆
        else:
            # 非弹幕：原有逻辑不变
            self.ltmem.record_user_message(uid, prompt)

        from func.pipeline.llm_toolbox import LLMToolboxBridge, ToolCallAccumulator
        tb = LLMToolboxBridge()
        merge_on = tb.merge_enabled()
        tools = tb.get_schemas() if merge_on else []
        if merge_on:
            plan = tb.pre_route_plan(prompt, uid)
            if plan is not None:
                name, arguments = plan
                self.log.info(f"[{traceid}] 本地规则硬触发命中 {name or '插件会话'}")
                if name:
                    # 走 hard_trigger：先进触发态，角色可拒绝（拒绝台词已 TTS 播报）
                    # 显式把本通道最近几轮带进工具上下文：硬触发在后台线程里
                    # 拿不到 MessageBuilder 的内存缓存，不带的话拟稿只能看 json 旧消息。
                    recent = None if is_danmaku else self.message_builder.history
                    ctx = tb.tool_context(prompt, uid, recent,
                                          scope="danmaku" if is_danmaku else "main")
                    Thread(target=tb.hard_trigger,
                           args=(name, arguments, uid, prompt, ctx), daemon=True).start()
                if is_danmaku:
                    if not assistant_only:
                        ShortMemory().save({"role": "user", "content": prompt, "type": short_type},
                                           short_limit, trim_mode=short_mode)
                else:
                    self.message_builder.add_user_message(uid, prompt)
                self.llmData.is_ai_ready = True
                from func.pipeline.llm_timer import LLMTimerBridge
                LLMTimerBridge().notify_ai_reply(source=source)
                return

        # 获取系统提示词（弹幕来源走弹幕专用提示词，否则走主链路提示词）
        if is_danmaku:
            system_prompt = self.prompt_get.get_danmaku_prompt(display_name, prompt, multi_user)
        else:
            # 三条前置判定只在后台跑，主回复一秒都不等它们：
            # 本轮直接用已经落地的结论（可能是上一轮的），本轮算完的从下一轮开始生效。
            hist = ShortMemory().load()
            turn = _PRE_JUDGE_STATE.begin_turn()
            pool = _pre_judge_pool()
            pool.submit(self._judge_rule, uid, prompt, hist, turn)
            pool.submit(self._judge_recall, prompt, display_name, turn)
            pool.submit(self._judge_topic, turn)

            explicit, recall, topic = _PRE_JUDGE_STATE.snapshot()
            system_prompt = self.prompt_get.get_system_prompt(
                display_name, prompt, recall=recall, explicit=explicit, topic=topic)

        if merge_on and tools:
            system_prompt = tb.attach_tool_hint(system_prompt)

        # 构建完整消息：系统提示词 + 短期记忆（历史）+ 当前消息
        messages = self.message_builder.build_messages(uid, system_prompt, prompt)

        # ===== 用户侧短期记忆 =====
        if is_danmaku:
            # 弹幕短期记忆：独立 type，按条裁剪，直接写 json
            if not assistant_only:
                ShortMemory().save(
                    {"role": "user", "content": prompt, "type": short_type},
                    short_limit, trim_mode=short_mode,
                )
        else:
            self.message_builder.add_user_message(uid, prompt)

        # 每次对话新建带流式状态的处理器（source 透传到 TTS：phone 语音不本地播放）
        output = Output(self.config, self.llmData, source=source)

        # 弹幕朗读前置段：先送 TTS 朗读（与回复共享 traceid，连续不插入）
        if preamble_text:
            output.send_preamble(preamble_text, traceid)

        acc = ToolCallAccumulator()
        merged = bool(merge_on and tools)
        # δ-mem：标记"本线程正在处理哪个用户的消息"。
        # 这样所有在本线程里调本地模型的调用点都自动带上该用户的记忆，
        # 不用逐个改；而 Thread(...) 起的后台工具任务拿不到这个标记，
        # 因此不会串人、也不会出现"写记忆的任务带着记忆去写"的自我污染。
        memory_options.set_current_uid(uid)
        # 显式再传一次（双保险；显式优先于线程上下文）
        mem_options = memory_options.as_options(uid)
        # 诊断：空回复时最需要知道的就是"这一轮到底带没带工具、带了几条、
        # prompt 有多长"。没有这三项，日志里只剩一行空的 [AI回复]，完全无从判断。
        self.log.debug(f"[{traceid}] 请求 LLM: merged={merged} tools={len(tools)} "
                       f"messages={len(messages)} "
                       f"chars={sum(len(str(m.get('content') or '')) for m in messages)}")
        if merged:
            stream = self.llm.chat_stream(
                messages, tools=tools, tool_choice="auto", enable_thinking=False,
                options=mem_options,
            )
        else:
            stream = self.llm.chat_stream(messages, options=mem_options)
        # 正文处理与非合并模式逐行一致：边流边送 TTS，不缓冲、不丢弃
        got_content = False
        for chunk in stream:
            if self.llmData.aborted(abort_token):
                break
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            content = getattr(delta, "content", None)
            if content:
                got_content = True
                output.process_chunk(content, traceid)
            if merged and getattr(delta, "tool_calls", None):
                acc.add(delta.tool_calls)

        if self.llmData.aborted(abort_token):
            self.log.info(f"[{traceid}] 已被新的输入打断，本轮不写记忆、不派发工具")
            self._discard_output()
            memory_options.clear_current_uid()
            self.llmData.is_ai_ready = True
            from func.pipeline.llm_timer import LLMTimerBridge
            LLMTimerBridge().notify_ai_reply(source=source)
            return

        # 模型只回了工具调用、一个字正文都没写 → final_text 会是空串，用户看到的是
        # "没回复"。本地 8B 特别容易这样（实测同一条消息：带 tools 时 0 字正文 +
        # 1 个 tool_call；不带 tools 时 59 字正文）。云端 DeepSeek 会顺口说一句
        # "好的，这就去发"，本地模型不会，所以这里必须补一句回执。
        if not got_content and merged and acc.has_calls():
            receipt = "好，我这就去办～"
            self.log.info(f"[{traceid}] 模型只回了工具调用、没有正文，补一句回执")
            output.process_chunk(receipt, traceid)
        elif not got_content:
            # 既没正文、也没工具调用 —— 这是个纯故障态，必须留下可诊断的现场。
            self.log.warning(
                f"[{traceid}] 模型没有输出任何正文（merged={merged} tools={len(tools)}）"
                f"：要么 prompt 被裁坏，要么模型提前 EOS。检查 svc_main 日志上一行的"
                f"「请求 LLM」记录与 meowllm 侧 truncated_requests")

        # 结束流式，获取清理后的完整回复（与非合并模式完全一致）
        final_text = output.finalize(traceid)

        # 线程上下文用到这里就够了：后面的记忆写入/工具分发都用显式 uid。
        # 不清的话，一旦哪天把 _ai_response 挪到线程池里，下一条消息就会
        # 继承上一个人的 uid（owner_for 的第三优先级），静默串人。
        memory_options.clear_current_uid()

        # 合并模式独有：仅把 LLM 分析出的工具调用交给 analysis（独立线程，不阻塞）
        if merged and acc.has_calls():
            Thread(target=self._dispatch_tool_calls,
                   args=(acc.payload(), uid, prompt, traceid), daemon=True).start()

        # 后置：异步调用工具更新情绪与性格（供下一轮 system prompt 使用，性格滞后一轮生效）
        if final_text:
            Thread(target=self._update_emotion_async, args=(prompt, final_text), daemon=True).start()

        # ===== δ-mem：把这轮对话追加进该用户自己的记忆矩阵 =====
        # 读（生成时按 uid 加载矩阵）在前，写在这里 —— 闭合"边说边更新"的环路。
        # 非阻塞、只认正式号、失败只记日志，绝不影响对话主链路。
        #
        # 与弹幕隔离保持一致（上面 record_ltmem / assistant_only 两个开关的意义不变）：
        #   * assistant_only：统一回复只该记助手侧，把一屏陌生人的弹幕写进某人记忆是错的；
        #   * record_ltmem=False：用户只要求记档案，不记流水；
        #   * multi_user：owner 只能是 uids[0]，而正文是全体内容 —— 必然写错人。
        dmem_allowed = (not mc) or (record_ltmem and not assistant_only)
        if final_text and dmem_allowed and not multi_user:
            try:
                from func.catbrain.UserMemory.identity.dmem_bridge import DmemBridge

                DmemBridge().remember(uid, prompt, final_text)
            except Exception:
                self.log.exception("δ-mem 记忆追加失败")

        # ===== 助手侧记忆（短期记忆 / 长期记忆 / 用户记忆） =====
        if is_danmaku:
            if final_text:
                # 弹幕短期记忆 assistant（按条裁剪）
                ShortMemory().save(
                    {"role": "assistant", "content": final_text, "type": short_type},
                    short_limit, trim_mode=short_mode,
                )
                if record_ltmem:
                    if assistant_only:
                        # 多弹幕统一回复：只记长期+摘要，不记用户记忆
                        self.ltmem.record_ltmem_only(AppConfig().ai_name, final_text)
                    else:
                        self.ltmem.record_ai_message(uid, AppConfig().ai_name, final_text)
                else:
                    if not assistant_only:
                        # 长期记忆关闭，但用户记忆仍记录 assistant
                        self.ltmem.record_ai_profile(uid, AppConfig().ai_name, final_text)
        else:
            if final_text:
                self.message_builder.add_assistant_message(uid, final_text, AppConfig().ai_name)
            if final_text:
                self.ltmem.record_ai_message(uid, AppConfig().ai_name, final_text)

        self.log.info(f"[{traceid}][AI回复]{final_text}")
        self.llmData.is_ai_ready = True
        # 通知主动回复模块：llm 完成回复（source 供导演判官过滤弹幕）
        from func.pipeline.llm_timer import LLMTimerBridge
        LLMTimerBridge().notify_ai_reply(source=source)

    # 情绪判定带多少条短期记忆（硬编码，不从配置读）
    EMOTION_MEMORY_LIMIT = 20

    def _emotion_history(self, prompt: str = "", reply_text: str = "") -> list:
        """情绪判定用的上下文：最近 EMOTION_MEMORY_LIMIT 条短期记忆

        只取 user/assistant 且有内容的条目；本轮的用户输入/回复已经写进短期记忆，
        这里去掉重复的尾部，避免同一句话在消息里出现两次。
        """
        try:
            items = ShortMemory().load()
        except Exception:
            self.log.exception("读取短期记忆失败（情绪判定）")
            return []
        history = []
        for item in items:
            role = str(item.get("role") or "")
            content = str(item.get("content") or "").strip()
            if role not in ("user", "assistant") or not content:
                continue
            history.append({"role": role, "content": content})
        history = history[-self.EMOTION_MEMORY_LIMIT:]
        if history and prompt and history[-1]["role"] == "user" \
                and history[-1]["content"] == str(prompt).strip():
            history.pop()
        if history and reply_text and history[-1]["role"] == "assistant" \
                and history[-1]["content"] == str(reply_text).strip():
            history.pop()
        return history

    def _update_emotion_async(self, prompt: str, reply_text: str):
        """后置情绪/性格更新：正文生成后单独调用工具，更新 latest_emotion.json"""
        try:
            emotion_controller = EmotionController()
            tools = emotion_controller.build_tools()
            tool_choice = emotion_controller.build_tool_choice()

            # 上下文 = 最近 EMOTION_MEMORY_LIMIT 条短期记忆 + 本轮输入/回复
            update_messages = [{"role": "system", "content": (
                "根据最近这段对话（含历史）判断角色此刻的情绪、强度与性格。"
                "情绪要贴着她刚说的话和当下的语气，别一直用同一个。"
            )}]
            update_messages.extend(self._emotion_history(prompt, reply_text))
            update_messages.append({"role": "user", "content": (
                f"本轮对话：\n用户说：{prompt}\n角色回复：{reply_text}\n"
                f"请判断角色此刻的情绪、强度与性格。"
            )})

            stream = self.llm.chat_stream(update_messages, tools=tools, tool_choice=tool_choice,
                                          enable_thinking=False)
            for chunk in stream:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                if delta.tool_calls:
                    emotion_controller.handle_stream_tool_calls(delta.tool_calls)

            if emotion_controller.tool_calls:
                emotion_controller.finalize()
        except Exception:
            self.log.exception("后置情绪更新异常")

    def _dispatch_tool_calls(self, calls: list, uid: str, prompt: str, traceid: str):
        try:
            from func.pipeline.llm_toolbox import LLMToolboxBridge
            # 这条日志以前没有：工具调用是"静默执行"的，出问题时日志里完全看不出
            # 模型到底调了哪个工具、有没有交给工具箱。本地模型尤其需要它。
            names = []
            for call in calls or []:
                fn = (call.get("function") or {}) if isinstance(call, dict) else {}
                names.append(fn.get("name") or "?")
            self.log.info(f"[{traceid}] 分发工具调用: {names or calls}")
            LLMToolboxBridge().handle_tool_calls(calls, uid, str(prompt or ""))
        except Exception:
            self.log.exception("工具分发异常")
