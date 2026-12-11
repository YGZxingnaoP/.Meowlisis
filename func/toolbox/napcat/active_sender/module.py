# -*- coding: utf-8 -*-
# func/toolbox/napcat/active_sender/module.py
# NapCat 主动发送模块：父级 QQ 动作入口（napcat_send）
#
# 分层：父级只看这一个入口；查群名、查好友、查 @ 成员全部在链路内部由
# subtools.py（内部子工具）完成，不注册到父级。解析不出来或有歧义时
# 不猜、不瞎发，直接发起 excuse 向用户追问。

import copy
import re
from typing import Dict, List, Optional, Tuple

from func.log.default_log import DefaultLog
from func.toolbox.trigger_rules import choose

# 「qq发消息」命中后要选的候选入口（发消息 / 指挥群机器人）
QQ_PICK_PROMPT = (
    "你在替角色决定「用哪个工具」满足对方这句话，只做工具选择，不要写回复正文。\n"
    "- napcat_send：替对方发消息 / 文件 / 链接给好友或群；要 @ 谁就把名字填进 mention。\n"
    "- napcat_ask_bot：指挥群里的机器人（如幻梦）执行指令（今日老婆 / 打卡 / 运势…）。\n"
    "判断依据是真实目的：让群机器人做事就选 napcat_ask_bot，"
    "绝不要用 napcat_send 在群里发一句话代替；只是把内容发给某人/某群才选 napcat_send。"
    "（napcat_send 的正文由系统根据上下文另行生成，你不要写正文；"
    "napcat_ask_bot 的 command 照填。）拿不准发给谁时把 need_clarify 设为 true，"
    "并在 clarify_question 里问用户。"
    "必须调用其中一个工具。"
)


def _group_hint(limit: int = 12) -> str:
    """选择器提示：给真实群名，群名要一字不差才解析得到"""
    try:
        from func.toolbox.napcat.active_sender.get_grouplist import TBGetGroupList
        rows = TBGetGroupList().get() or []
    except Exception:
        return ""
    names = []
    for row in rows:
        name = str((row or {}).get("group_name") or "").strip()
        if name and name not in names:
            names.append(name)
    if not names:
        return ""
    return ("可用的群（group_name / target 必须从下面一字不差照抄一个，"
            "用户说的群名可能少了几个字）：" + "、".join(names[:limit]))



class TBNapcatActiveModule:
    """NapCat 主动发送模块入口：父级只暴露 napcat_send。

    执行顺序：
    1) 先解析目标（群名→群号、昵称→QQ号、@名字→QQ号）：解析不出来 / 歧义 →
       excuse 追问，补一次再解析，仍不行就明确返回未发送；
    2) 再定内容：上层直传了 text/url/file_path 就直接用；只有意图（request）时，
       用「已解析的目标 + 当前通道的短期记忆 + 角色人设」拟稿；
    3) 发送。正文只由 _draft 生成，选择阶段不允许填 text。
    """

    TOOL_NAME = "napcat_send"

    # 触发选择阶段只选工具/目标：正文必须由 _draft 统一生成，选择器
    # 没有角色人设、短期记忆和目标信息，不能代写正文。
    CHOICE_DROP_FIELDS = ("text",)

    # 命中「qq发消息」→ 必然触发；发消息还是指挥机器人，由角色在候选里选
    TRIGGER_RULES = (
        choose(
            candidates=("napcat_send", "napcat_ask_bot"),
            words=("qq发消息", "QQ发消息"),
            prompt=QQ_PICK_PROMPT,
            hint=_group_hint,
            fallback="napcat_send",
            speak_result=True,
        ),
    )

    def __init__(self):
        self.log = DefaultLog().getLogger()
        self._meowid = ""
        # 父级注入的上下文（短期记忆等）：拟稿时作为历史消息带上
        self._context = {}

    def set_meowid(self, meowid: str):
        """注入当前用户（供 excuse 询问时使用）"""
        self._meowid = meowid or ""

    def set_context(self, context: Dict):
        """注入父级上下文：short_memory 用于拟稿时理解上下文"""
        self._context = dict(context or {})

    # ==================== 父级 schema ====================
    def build_tools(self) -> List[Dict]:
        """父级唯一入口 schema：目标与内容都直传，查找在链路内部完成"""
        return [{
            "type": "function",
            "function": {
                "name": self.TOOL_NAME,
                "description": (
                    "通过 QQ 主动给好友或群发送消息、链接、图片、文件，也可在群里 @ 某个成员。"
                    "发给谁直接写群名、群号、好友昵称或 QQ 号（要 @ 谁就把名字填进 mention），"
                    "系统会在内部解析目标，不需要事先查好友列表或群列表。"
                    "拿不准发给谁或发什么时，把 need_clarify 设为 true 并给出 clarify_question。"
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "target_type": {
                            "type": "string",
                            "enum": ["friend", "group"],
                            "description": "发送目标类型：friend 好友 / group 群聊",
                        },
                        "target": {
                            "type": "string",
                            "description": "发送目标：群名、群号、好友昵称、备注或 QQ 号",
                        },
                        "mention": {
                            "type": "string",
                            "description": "群聊里要 @ 的成员：群名片、昵称或 QQ 号，可空",
                        },
                        "content_type": {
                            "type": "string",
                            "enum": ["text", "link", "file", "image"],
                            "description": "要发送的内容类型",
                        },
                        "text": {"type": "string", "description": "content_type=text 时的正文"},
                        "url": {"type": "string", "description": "content_type=link 时的链接"},
                        "file_path": {
                            "type": "string",
                            "description": "content_type=file/image 时的本地文件或图片路径",
                        },
                        "request": {
                            "type": "string",
                            "description": "发送需求描述（可选）：给小王发一句生日快乐 / 在某个群发活动通知",
                        },
                        "need_clarify": {
                            "type": "boolean",
                            "description": "目标或内容不确定时置 true，由系统向用户追问",
                        },
                        "clarify_question": {
                            "type": "string",
                            "description": "need_clarify=true 时要问用户的问题",
                        },
                    },
                    "required": ["target_type"],
                },
            },
        }]

    def build_choice_tools(self) -> List[Dict]:
        """选择阶段 schema：去掉 text，正文只能由 _draft 生成"""
        schemas = copy.deepcopy(self.build_tools())
        for schema in schemas:
            props = (schema.get("function", {}).get("parameters", {})
                     .get("properties", {}))
            for field in self.CHOICE_DROP_FIELDS:
                props.pop(field, None)
        return schemas

    # ==================== 父级分发 ====================
    def dispatch(self, name: str, arguments: Dict) -> str:
        if name != self.TOOL_NAME:
            return f"错误：未知工具 {name}"
        args = arguments or {}
        # 规则硬触发只给 request、不带 target_type：留空表示群/好友都查，解析出结果再定
        raw_type = str(args.get("target_type") or "").strip()
        target_type = raw_type if raw_type in ("friend", "group") else ""
        target = str(args.get("target") or "").strip()
        mention = str(args.get("mention") or args.get("at_name") or "").strip()
        content_type = str(args.get("content_type") or "")
        text = str(args.get("text") or "")
        url = str(args.get("url") or "")
        file_path = str(args.get("file_path") or "")
        # 原始用户消息优先：选择器可能只给一句转述，拟稿要用原话
        request = str(self._context.get("text") or args.get("request") or "").strip()

        # 上层 AI 已判定信息不足 → 先向用户追问，补齐后再执行
        if bool(args.get("need_clarify")):
            question = str(args.get("clarify_question") or
                           "你想把这条消息发给谁？发什么内容呢？")
            answer = self._ask(question)
            if answer:
                if not target:
                    target = answer
                request = self._join_request(request, answer)

        from func.toolbox.napcat.active_sender import subtools
        from func.toolbox.napcat.active_sender.sender import TBSender
        err = TBSender().check_active_send()
        if err:
            return err

        # 先定目标：正文可能依赖收信人（昵称/备注/群名/@对象）
        resolved, why, ask, candidates = self._resolve(target_type, target, mention)
        if resolved is None:
            question = self._clarify_question(why, ask, target_type, candidates)
            answer = self._ask(question)
            if answer:
                if ask == "mention":
                    mention = answer
                else:
                    target = answer
                request = self._join_request(request, answer)
                resolved, why, _ask, _cand = self._resolve(target_type, target, mention)
        if resolved is None:
            self.log.info(f"[napcat_send] 目标未确定，未发送：{why}")
            return f"未发送：{why}"
        if not resolved.get("group_id"):
            mention = ""          # @ 只对群聊生效

        direct = subtools.direct_content(content_type, text, url, file_path)
        if not (direct.get("text") or direct.get("url") or direct.get("file_path")):
            # 明确要链接/文件/图片但缺地址/路径：先问，不要拿正文顶替
            missing = self._missing_content(content_type)
            if missing:
                answer = self._ask(missing)
                if not answer:
                    return "未发送：没有拿到要发送的内容"
                if str(content_type).strip().lower() == "link":
                    url = answer
                else:
                    file_path = answer
                direct = subtools.direct_content(content_type, "", url, file_path)
            else:
                # 只有意图 → 用已解析的目标 + 短期记忆 + 角色人设拟稿
                drafted = self._draft(request, resolved, mention)
                if drafted:
                    self.log.info(f"[napcat_send] 角色拟稿: {drafted[:40]}")
                    direct = subtools.direct_content("text", drafted, "", "")
                else:
                    hint = f"（{request}）" if request else ""
                    answer = self._ask(f"这条消息要发什么内容呀{hint}？给我一句话就行。")
                    if not answer:
                        return "未发送：没有拿到要发送的内容"
                    direct = subtools.direct_content("text", answer, "", "")

        send_type = target_type or ("group" if resolved.get("group_id") else "friend")
        return self._do_send(send_type, resolved, direct)

    @staticmethod
    def _join_request(request: str, answer: str) -> str:
        """把追问得到的补充信息并回原需求，拟稿时能看到用户补的那一句"""
        body = str(request or "").strip()
        extra = str(answer or "").strip()
        if not extra or extra in body:
            return body
        return f"{body}\n{extra}".strip() if body else extra

    @staticmethod
    def _missing_content(content_type: str) -> str:
        """明确要发链接/文件/图片但没给地址时，返回要追问的问题"""
        ct = str(content_type or "").strip().lower()
        if ct == "link":
            return "链接地址给我一下吧？"
        if ct == "file":
            return "要发的文件路径是什么？"
        if ct == "image":
            return "要发的图片路径是什么？"
        return ""

    # ==================== 链路内部查找 ====================
    def _resolve(self, target_type: str, target: str, mention: str
                 ) -> Tuple[Optional[Dict], str, str, list]:
        """内部子工具搜索目标，返回 (resolved, why, 待追问字段: target/mention, 候选)

        群名/好友先拉全量列表再按归一化 + 拼音 + 相似度排序（subtools.find_group /
        find_friend），只有能确定时才直接用；多个都像或只有错字级相似 → 交追问确认。
        """
        from func.toolbox.napcat.active_sender import subtools
        target = str(target or "").strip()
        mention = str(mention or "").strip()
        if not target:
            return None, "还不知道这条消息要发给谁", "target", []
        if str(target_type) not in ("friend", "group"):
            return self._resolve_any(target, mention)
        if str(target_type) == "group":
            group, why, candidates = subtools.find_group_row(target)
            if not group:
                return None, why, "target", candidates
            gid = str(group.get("group_id") or "")
            if mention:
                row = subtools.find_member(gid, mention)
                if not row:
                    members = subtools.member_names(gid, query=mention)
                    tail = f"（群里的人：{members}）" if members else ""
                    return None, f"群 {gid} 里没找到成员「{mention}」{tail}", "mention", []
                return {"group_id": gid, "group": group, "member": row}, "", "", candidates
            return {"group_id": gid, "group": group, "member": None}, "", "", candidates
        friend, why, candidates = subtools.find_friend_row(target)
        if not friend:
            return None, why, "target", candidates
        return {"user_id": str(friend.get("user_id") or ""), "friend": friend}, "", "", candidates

    def _resolve_any(self, target: str, mention: str
                     ) -> Tuple[Optional[Dict], str, str, list]:
        """未指定 target_type（规则硬触发）时的目标解析：群/好友两表都查。

        只有一边能确定才直接用；两边都能确定时，名称带「群」按群处理，否则交追问，
        不猜、不瞎发。
        """
        from func.toolbox.napcat.active_sender import subtools
        group, g_why, g_cand = subtools.find_group_row(target)
        friend, f_why, f_cand = subtools.find_friend_row(target)
        gid = str((group or {}).get("group_id") or "")
        uid = str((friend or {}).get("user_id") or "")
        candidates = (g_cand + f_cand)[:6]
        if gid and (not uid or "群" in target):
            if mention:
                row = subtools.find_member(gid, mention)
                if not row:
                    members = subtools.member_names(gid, query=mention)
                    tail = f"（群里的人：{members}）" if members else ""
                    return None, f"群 {gid} 里没找到成员「{mention}」{tail}", "mention", []
                return {"group_id": gid, "group": group, "member": row}, "", "", candidates
            return {"group_id": gid, "group": group, "member": None}, "", "", candidates
        if uid and not gid:
            return {"user_id": uid, "friend": friend}, "", "", candidates
        if uid and gid:
            return None, f"「{target}」既像好友也像群，我不确定该发哪里", "target", candidates
        why = g_why if "群" in target else (f_why or g_why)
        return None, str(why or f"没有能确定是「{target}」的好友或群"), "target", candidates

    def _clarify_question(self, why: str, ask: str, target_type: str,
                          candidates: list) -> str:
        """按「缺哪个字段」构造追问；带排序后的候选，用户一句话就能确认"""
        if ask == "mention":
            return f"{why}，你希望 @ 谁呢？给我名字或 QQ 号都行。"
        names = [n for _s, n in (candidates or [])[:5] if n]
        if names:
            return f"{why}，你要找的是不是：{'、'.join(names)}？回一句名字或号码就行。"
        if "还不知道" in why:
            return "这条消息要发给谁呀？给我昵称、群名或号码都行。"
        return f"{why}，你再说一下具体是哪个，或者直接给我号码也行。"

    def _ask(self, question: str) -> str:
        """发起 excuse 追问（阻塞等用户补充，超时/未启用返回空串）"""
        try:
            from func.toolbox.excuse import TBExcuse
            return str(TBExcuse().ask(question, meowid=self._meowid) or "").strip()
        except Exception:
            self.log.exception("[napcat_send] excuse 追问失败")
            return ""

    # ==================== 角色拟稿 ====================
    def _history(self):
        """父级注入的短期记忆（只取 user/assistant 且有内容的消息）"""
        out = []
        for msg in (self._context.get("short_memory") or []):
            try:
                role = str(msg.get("role") or "")
                content = str(msg.get("content") or "").strip()
            except Exception:
                continue
            if role in ("user", "assistant") and content:
                out.append({"role": role, "content": content})
        return out

    def _draft(self, request: str, resolved: Dict, mention: str = "") -> str:
        """目标已确定、只有意图时，由角色自己写出一条要发出去的正文"""
        from func.toolbox.napcat.active_sender import subtools
        request = str(request or "").strip()
        if not request:
            return ""
        llm = subtools.toolbox_llm()
        if not llm or not getattr(llm, "client", None):
            self.log.warning("[napcat_send] 拟稿 LLM 不可用，改为追问内容")
            return ""
        speaker = subtools.speaker_name(self._meowid)
        request_for_llm = self._shift_first_person(request, speaker)
        target_desc = self._target_desc(resolved, mention)
        mention_name = self._member_name(resolved) or mention
        extra = ""
        if mention_name:
            extra = f"\n（@{mention_name} 由系统单独 @ 出去，正文里不要再写 @{mention_name}）"
        try:
            messages = [{"role": "system",
                         "content": subtools.draft_prompt(self._meowid, request_for_llm)}]
            messages.extend(self._history())
            messages.append({"role": "user", "content": (
                f"发给谁：{target_desc}\n"
                f"{speaker}的要求：{request_for_llm}\n"
                f"如果上面的要求里已经有明确要原样发送的原话（引号/冒号后的句子），就原样输出那句；"
                f"否则用你自己的话把{speaker}的意思重新组织一遍（不要照抄要求），只输出消息正文。"
                f"正文里不要出现「去qq发消息」「跟他说」这类指令词，只写你要对收信人说的话。"
                f"注意：{speaker}原话里的「我」指{speaker}本人，不是你自己；替{speaker}传话时要用「{speaker}/他」当主语。{extra}"
            )})
            resp = llm.chat(messages)
        except Exception:
            self.log.exception("[napcat_send] 拟稿失败，改为追问内容")
            return ""
        if not resp or not resp.choices:
            return ""
        text = self._clean_draft(resp.choices[0].message.content)
        # 兜底：说话人不是“主人”时，别让拟稿把人称写成主人
        if text and speaker and speaker != "主人" and "主人" in text:
            text = text.replace("主人", speaker)
        # @ 由系统单独发出，正文开头自带的 @名字 去掉，避免重复 @
        if text and mention_name:
            for name in {mention_name, str(mention or "")}:
                if not name:
                    continue
                text = re.sub(r"^@\s*" + re.escape(name) + r"[\s:：,，]*", "", text).strip()
        return text

    @staticmethod
    def _target_desc(resolved: Dict, mention: str = "") -> str:
        """把已解析的目标转成拟稿能看懂的收信人描述"""
        resolved = resolved or {}
        gid = str(resolved.get("group_id") or "")
        if gid:
            group = resolved.get("group") or {}
            name = str(group.get("group_name") or "").strip()
            desc = f"群「{name}」（群号 {gid}）" if name else f"群（群号 {gid}）"
            member = resolved.get("member") or {}
            if member:
                mname = str(member.get("card") or member.get("nickname")
                            or member.get("user_id") or "").strip()
                desc += f"，要 @ {mname}"
            elif mention:
                desc += f"，要 @ {mention}"
            return desc
        friend = resolved.get("friend") or {}
        name = str(friend.get("remark") or friend.get("nickname") or "").strip()
        uid = str(resolved.get("user_id") or "")
        if name and uid:
            return f"好友「{name}」（QQ {uid}）"
        if uid:
            return f"好友（QQ {uid}）"
        return "好友"

    @staticmethod
    def _member_name(resolved: Dict) -> str:
        """已解析的 @ 成员展示名（群名片优先，其次昵称，最后 QQ 号）"""
        member = (resolved or {}).get("member") or {}
        return str(member.get("card") or member.get("nickname")
                   or member.get("user_id") or "").strip()

    @staticmethod
    def _shift_first_person(text, speaker):
        """把说话人原话里的第一人称换成名字，避免拟稿把“我”当成角色自己。

        引号里的原话不转换：那是「要原样发送的内容」，不是说话人的转述。
        """
        s = str(text or "")
        speaker = str(speaker or "").strip()
        if not s or not speaker:
            return s
        pairs = {"「": "」", "『": "』", "“": "”", '"': '"'}
        out, buf = [], []
        quote = ""

        def flush():
            if not buf:
                return
            part = "".join(buf)
            part = part.replace("我们", speaker + "们")
            part = part.replace("我的", speaker + "的")
            part = part.replace("我", speaker)
            out.append(part)
            buf.clear()

        for idx, ch in enumerate(s):
            if quote:
                out.append(ch)
                if ch == quote:
                    quote = ""
                continue
            if ch == "：" or (ch == ":" and not re.match(r"[/\\\d]", s[idx + 1:idx + 2] or "")):
                # 冒号后是用户给出的原话，按原样保留，不转换人称
                # （排除 URL 的 :// 和时间 10:30）
                flush()
                out.append(s[idx:])
                return "".join(out)
            if ch in pairs:
                flush()
                quote = pairs[ch]
                out.append(ch)
                continue
            buf.append(ch)
        flush()
        return "".join(out)

    @staticmethod
    def _clean_draft(text) -> str:
        """清洗拟稿：去掉「正文：」这类前缀和包裹引号，只留消息本身"""
        s = str(text or "").strip()
        if not s:
            return ""
        s = re.sub(r"^(消息内容|消息|正文|内容|发送内容)\s*[:：]\s*", "", s)
        return s.strip().strip('"“”\'‘’「」『』').strip()

    # ==================== 内部子工具发送 ====================
    def _do_send(self, target_type: str, resolved: Dict, direct: Dict) -> str:
        from func.toolbox.napcat.active_sender import subtools
        kind = str(direct.get("type") or "")
        text = str(direct.get("text") or "")
        group_id = resolved.get("group_id")
        user_id = resolved.get("user_id")
        member = resolved.get("member") or {}
        target_id = str(group_id or user_id or "")

        if member and group_id and kind == "text":
            # @ 由系统单独发出；正文开头自带的 @名字 去掉，避免重复 @
            mname = str(member.get("card") or member.get("nickname")
                        or member.get("user_id") or "").strip()
            if text and mname:
                text = re.sub(r"^@\s*" + re.escape(mname) + r"[\s:：,，]*", "", text).strip()
            return subtools.dispatch("send_qq_at", {
                "group_id": group_id,
                "user_id": str(member.get("user_id") or ""),
                "text": text,
            })
        if member and kind != "text":
            self.log.warning("[napcat_send] @ 只对文本生效，本次按普通内容发送")

        if kind == "link":
            return subtools.dispatch("send_qq_link", {
                "target_type": target_type, "target_id": target_id,
                "url": direct.get("url") or "", "desc": text,
            })
        if kind == "image":
            return subtools.dispatch("send_qq_image", {
                "target_type": target_type, "target_id": target_id,
                "file_path": direct.get("file_path") or "",
            })
        if kind == "file":
            return subtools.dispatch("send_qq_file", {
                "target_type": target_type, "target_id": target_id,
                "file_path": direct.get("file_path") or "",
            })
        return subtools.dispatch("send_qq_message", {
            "target_type": target_type, "target_id": target_id, "text": text,
        })
