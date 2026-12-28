# -*- coding: utf-8 -*-
# gui/tools/log_rules.py
r"""日志分类器：把原始工程日志精简成轻盈可爱的「她在做什么」事件流。

四层（tier）：
    story  主人关心的高光事件：聊天、画画、合成、识别、表情、听歌、手机操作、启停
    warn   真正值得留意的提醒（过滤掉框架/库的无害启动警告）
    error  真出问题（含堆栈归并 / 连接中断故障）
    bg     后台管道细节：轮询、进度条、参数注入、模型载入刷屏、重复协作行
           —— 默认折叠只计数，一键可展开

约定：
    - EVENTS 短句不含变量（稳定 i18n key，中英文共用），提取值放 detail；
    - detail 自动剥离 [uuid] / (target=...) 等调试尾巴，情绪/工具名转成可读词。
"""

import re

TIER_STORY = 'story'
TIER_WARN = 'warn'
TIER_ERROR = 'error'
TIER_BG = 'bg'

SCENE_CHAT = 'chat'      # 聊天
SCENE_VOICE = 'voice'    # 语音（SoVITS / SenseVoice）
SCENE_PHONE = 'phone'    # 手机（CatPaws）
SCENE_PAINT = 'paint'    # 画图（ComfyUI / Flux）
SCENE_SING = 'sing'      # 唱歌
SCENE_MIND = 'mind'      # 心情
SCENE_SYS = 'sys'        # 系统

# 情绪代码 → 可爱中文短词（前端再用 _t() 翻译成英文）
EMOTION_LABELS = {
    'happy': '开心 ✨', 'joy': '雀跃 ✨', 'excited': '兴奋 ✨',
    'blush': '脸红红 💗', 'shy': '害羞 💗', 'love': '心动贴贴 💕',
    'approve': '乖巧赞同 🐾', 'proud': '小得意 😼', 'smug': '小得意 😼',
    'sad': '委屈巴巴 💧', 'cry': '想哭哭 💧', 'lonely': '有点孤单 🌙',
    'angry': '气鼓鼓 💢', 'annoyed': '撇嘴不爽 💢', 'jealous': '吃醋啦 💢',
    'surprise': '吓一跳 ❗', 'surprised': '吓一跳 ❗', 'shock': '震惊 ❗',
    'confused': '歪头疑惑 ❓', 'think': '认真思考 💭', 'curious': '好奇凑近 👀',
    'sleepy': '犯困打哈欠 💤', 'tired': '累瘫啦 💤', 'calm': '安安静静 ☁️',
    'neutral': '平平静静 ☁️', 'tease': '调皮坏笑 😼', 'playful': '调皮坏笑 😼',
}

# 工具内部名 → 友好中文短词（前端同样走 _t()）
TOOL_LABELS = {
    'use_vision': '偷看一眼画面',
    'flux_paint': '画画工具',
    'paint': '画画工具',
    'search': '查资料',
    'web_search': '上网查资料',
    'sing': '点歌翻唱',
    'music': '音乐播放',
    'catpaws': '手机操控',
    'reminder': '记事提醒',
    'weather': '查天气',
}

# ============================================================================
# 1. 噪音规则：命中即折叠到 bg（按类别汇总计数，绝不刷屏）
# ============================================================================
NOISE_RULES = [
    # 1.1 HTTP / Uvicorn 访问日志
    ('access', re.compile(
        r'^\d+\.\d+\.\d+\.\d+\s*-\s*-\s*\[[^\]]+\]\s*"(?:GET|POST|PUT|HEAD|DELETE)\s|'
        r'^INFO:\s+\d+\.\d+\.\d+\.\d+:\d+\s*-\s*"(?:GET|POST|PUT|HEAD|DELETE)\s')),
    # 1.2 桌面宠 / VTS 帧级注入与表情同步冗余
    ('frame', re.compile(r'\[vts\]\s*注入参数|\[VTS表情\]|\[桌宠表情\]')),
    # 1.3 tqdm 进度条（含 \r 残留）
    ('progress', re.compile(r'\d+%\|[^|]*\|\s*\d+/\d+|it/s\]|s/it\]|\[\d+:\d+<')),
    # 1.4 TTS / 音频管道内部细节（SoVITS 每次推理附带的模型路径行也折叠）
    ('tts-pipe', re.compile(
        r'\[TTS->phone\]|播放片段\s*\d+|\[字幕\]\s*chatStatus|'
        r'Using (?:GPT|SoVITS) model:|音频流中断超过')),
    # 1.5 语音识别过程噪音（声纹逐个比对、说话边界、普通客户端进出）
    ('asr-pipe', re.compile(
        r'声纹相似度\s*\[|客户端(?:开始|结束)说话|说话结束，触发识别|'
        r'客户端连接关闭|客户端断开，当前连接数|新客户端连接，当前连接数|'
        r'sensevoice 未启用|SenseVoice 后台线程已启动')),
    # 1.6 已知无害连接抖动
    ('conn-quiet', re.compile(
        r'WinError 1005[34]|ConnectionAbortedError|ConnectionResetError|'
        r'RemoteDisconnected|no close frame received or sent|'
        r'InvalidUpgrade: invalid Connection header')),
    # 1.7 服务未起时的周期性重试
    ('retry', re.compile(r'识别服务未就绪|后台每秒重试|稍后自动连上')),
    # 1.8 已知无影响的跳过与未连提示
    ('known-fail', re.compile(
        r'δ-mem 追加失败|VtubeStudio 尚未连接|桌宠尚未连接|'
        r'引擎未开启或不可达|本次指令已跳过')),
    # 1.9 判定过程与群聊内部重复调度（只留真正发出去的那一条，避免 1 次发言刷 3 行）
    ('judge', re.compile(
        r'\[narration\]|\[表情\]\s*(?:概率|未命中|命中)|'
        r'\[改图判定\]\s*(?:无改图窗口|命中改图窗口)|'
        r'\[群续聊\]|\[NapCat缓冲\]|\[NapCat群缓冲\]|'
        r'\[群聊协调器\]\s*派发群|\[NapCat群聊\]\s*(?:回复|关键词命中)|'
        r'NapCat 群聊\s*→\s*LLM|未命中工具，走正常回复|'
        r'\[pc_power\]\s*主人说话|用户档案已更新')),
    # 1.10 第三方库 / ComfyUI / FunASR 模型加载刷屏与无害警告
    ('model-load', re.compile(
        r'trust_remote_code|On windows we are currently forcing single GPU|'
        r'WARNING WARNING WARNING|^_{8,}$|funasr version:|'
        r'download models from model hub|Loading pretrained params|'
        r'^\|\s*(?:register name|[A-Za-z0-9_]+)\s*\||^\s*-{5,}\s*\*\*|'
        r'USDU batch patches|Impact Pack|0 models unloaded|'
        r'Comfy model compiler|prepared for dynamic VRAM|'
        r'CLIP/text encoder model load device|声纹数据库:')),
    # 1.11 启动横幅 / 分隔线 / 插件清单
    ('banner', re.compile(r'^[=\-_*]{6,}$|^插件已(?:加载|关闭)')),
    # 1.12 其它内部诊断
    ('diag', re.compile(
        r'请求 LLM:\s*merged=|分发工具调用:|客户端就绪|'
        r'\[奖励\]\s*启动消耗|已启用 Minecraft 日志读取|'
        r'SenseVoice\s*→\s*(?:LLM|Toolbox)')),
]

# 连接类真故障
CONN_ERROR = re.compile(
    r'WinError 1006[01]|WinError 1005[0-9]|WinError 1006[0-9]|'
    r'ConnectionRefusedError|NewConnectionError|Max retries exceeded|'
    r'目标计算机积极拒绝|远程主机强迫关闭|你的主机中的软件中止|'
    r'BrokenPipeError|ConnectionError')

FAULT_START = re.compile(
    r'^(?:Traceback \(most recent call last\)|Exception occurred during processing of request|'
    r'Exception in thread|[-]{10,}$|.+?Error: )')
FAULT_CONT = re.compile(
    r'^(?:  File "|    |\s+[~^]{3,}$|[-]{10,}$|Traceback |\w*(?:Error|Exception)\b)')

# ============================================================================
# 2. 高光事件（story）：短句轻盈可爱，不含变量，稳定作为 i18n key
#    结构：(正则, 短句key, 取值组号, 场景, 图标, 可选清洗类型)
# ============================================================================
EVENTS = [
    # ---------- 聊天：收到 / 回复 ----------
    (re.compile(r'消息入队\s*[:：]\s*(.+)$'), '收到消息啦', 1, SCENE_CHAT, 'in', 'text'),
    (re.compile(r'\[AI回复\]\s*(.+)$'), '喵呜回复', 1, SCENE_CHAT, 'say', 'text'),
    (re.compile(r'\[CatPaws\]\s*台词[：:]\s*(.+)$'), '喵呜碎碎念', 1, SCENE_PHONE, 'say', 'text'),
    (re.compile(r'\[CatPaws\]\s*提问已回答'), '记下你的回答啦', None, SCENE_PHONE, 'in', ''),
    (re.compile(r'\[CatPaws\]\s*链路启动'), '接管手机中', None, SCENE_PHONE, 'phone', ''),
    (re.compile(r'\[CatPaws\]\s*链路结束'), '手机操作收工', None, SCENE_PHONE, 'phone', ''),
    (re.compile(r'\[CatPaws\]\s*触发'), '准备伸爪操作手机', None, SCENE_PHONE, 'phone', ''),

    # ---------- QQ 收发（精简不重复） ----------
    (re.compile(r'\[NapCat\]\s*发送群@文本'), '群里戳了戳对方', None, SCENE_CHAT, 'out', ''),
    (re.compile(r'\[NapCat\]\s*发送群文本'), '群里冒泡啦', None, SCENE_CHAT, 'out', ''),
    (re.compile(r'\[NapCat\]\s*发送群图片'), '往群里丢了张图', None, SCENE_CHAT, 'pic', ''),
    (re.compile(r'\[NapCat\]\s*发送群文件'), '往群里传了文件', None, SCENE_CHAT, 'file', ''),
    (re.compile(r'\[NapCat\]\s*发送图片'), '发了张美图', None, SCENE_CHAT, 'pic', ''),
    (re.compile(r'\[NapCat\]\s*发送文本'), '悄悄回了消息', None, SCENE_CHAT, 'out', ''),
    (re.compile(r'\[NapCat\]\s*回复\s*([^\s:：]+)'), '回复了小伙伴', 1, SCENE_CHAT, 'out', 'text'),
    (re.compile(r'\[插件\]\s*(\S+)\s*接管'), '小插件接手啦', 1, SCENE_CHAT, 'gear', 'text'),
    (re.compile(r'发送表情[:：]\s*([^\s（(]+(?:\([^)]*\))?)'), '甩了个表情包', 1, SCENE_CHAT, 'emoji', 'text'),

    # ---------- 工具 / 画图（注意：本地规则硬触发命中 放前面防误捕 "命中"） ----------
    (re.compile(r'本地规则硬触发命中\s+(\S+)'), '顺手调用了小工具', 1, SCENE_SYS, 'tool', 'tool'),
    (re.compile(r'规则硬触发\s+([^\s:：]+)'), '顺手调用了小工具', 1, SCENE_SYS, 'tool', 'tool'),
    (re.compile(r'\[改图判定\]\s*判定为「改图」'), '接着润色改图', None, SCENE_PAINT, 'paint', ''),
    (re.compile(r'\[改图判定\]\s*判定为「非改图」'), '这次重新起稿', None, SCENE_PAINT, 'paint', ''),
    (re.compile(r'开始作画|Flux 绘画 QQ 开局'), '拿起画笔开画', None, SCENE_PAINT, 'paint', ''),
    (re.compile(r'画完了|已发送绘画|出图完成'), '画好送出去啦', None, SCENE_PAINT, 'sparkle', ''),
    (re.compile(r'\bgot prompt\b'), '画室接到新稿啦', None, SCENE_PAINT, 'paint', ''),
    (re.compile(r'Prompt executed in ([\d.]+\s*seconds)'), '画作渲染完成', 1, SCENE_PAINT, 'sparkle', 'dur'),
    (re.compile(r'\[视觉\]\s*视觉回复已发'), '瞄了眼画面并回应', None, SCENE_VOICE, 'eye', ''),

    # ---------- 唱歌 ----------
    (re.compile(r'接下来播放《(.+?)》'), '切歌播放啦', 1, SCENE_SING, 'music', 'text'),
    (re.compile(r'接下来翻唱《(.+?)》'), '开嗓翻唱中', 1, SCENE_SING, 'music', 'text'),

    # ---------- 心情 ----------
    (re.compile(r'情绪指令\s*[:：]\s*(\w+)\s*\(intensity=([\d.]+)\)'),
     '心情切换', 1, SCENE_MIND, 'heart', 'emotion'),

    # ---------- 语音（SoVITS + SenseVoice） ----------
    (re.compile(r"Starting Stream inference for text:\s*'(.+?)'"),
     '合成语音中', 1, SCENE_VOICE, 'voice', 'text'),
    (re.compile(r'识别结果[:：]\s*\[[^\]]+\]\s*(.+?)\s*(?:\(([\d.]+s)\))?$'),
     '听清你说啦', 1, SCENE_VOICE, 'mic', 'asr'),
    (re.compile(r'已连接 SenseVoice 服务器'), '小耳朵连上线啦', None, SCENE_VOICE, 'mic', ''),
    (re.compile(r'SenseVoice WebSocket 服务已启动'), '语音识别就绪啦', None, SCENE_VOICE, 'mic', ''),
    (re.compile(r'声纹模型加载完成'), '声纹小模型备妥', None, SCENE_VOICE, 'mic', ''),
    (re.compile(r'Uvicorn running on|Application startup complete'), '语音合成就绪啦', None, SCENE_VOICE, 'voice', ''),

    # ---------- 系统 / 启停 ----------
    (re.compile(r'开始启动人工智能【(.+?)】'), '正在唤醒', 1, SCENE_SYS, 'power', 'text'),
    (re.compile(r'AI虚拟主播-启动成功'), '满血苏醒啦', None, SCENE_SYS, 'sparkle', ''),
    (re.compile(r'已连接\s*NapCat'), 'QQ 通道连上啦', None, SCENE_SYS, 'link', ''),
    (re.compile(r'NapCat\s*客户端已启动'), 'QQ 客户端就绪', None, SCENE_SYS, 'link', ''),
    (re.compile(r'NapCat\s*已停止'), 'QQ 通道已休息', None, SCENE_SYS, 'link', ''),
    (re.compile(r'连接异常.*(?:重连|重试)'), 'QQ 信号波动，重连中', None, SCENE_SYS, 'link', ''),
]

# ============================================================================
# 3. 兜底：按来源模块定级
# ============================================================================
SRC_TIER = [
    (re.compile(r'func[\\/]tts[\\/]'), TIER_BG),
    (re.compile(r'func[\\/]pipeline[\\/](llm_tts|toolbox_tts|subtitle|llm_emotion)'), TIER_BG),
    (re.compile(r'func[\\/]toolbox[\\/]port[\\/]'), TIER_BG),
    (re.compile(r'func[\\/]sensevoice[\\/]'), TIER_BG),
    (re.compile(r'func[\\/]vts[\\/]'), TIER_BG),
    (re.compile(r'func[\\/]catbrain[\\/]'), TIER_BG),
    (re.compile(r'func[\\/]llm[\\/]'), TIER_BG),
    (re.compile(r'func[\\/]toolbox[\\/]napcat[\\/]analysis'), TIER_BG),
    (re.compile(r'func[\\/]'), TIER_BG),
    (re.compile(r'api\.py'), TIER_BG),
]

_UUID_PREFIX = re.compile(r'^\[[0-9a-fA-F-]{8,}\]\s*')
_TARGET_TAIL = re.compile(r'[（(]target=[^）)]+[）)]')


def _clean_detail(raw, kind=''):
    s = (raw or '').strip()
    if not s:
        return ''
    s = _UUID_PREFIX.sub('', s)
    s = _TARGET_TAIL.sub('', s).strip()
    if kind == 'emotion':
        return EMOTION_LABELS.get(s.lower(), s)
    if kind == 'tool':
        key = s.rstrip(':：,，').lower()
        return TOOL_LABELS.get(key, s)
    if kind == 'dur':
        return s.replace('seconds', 's').replace(' ', '')
    if kind == 'asr':
        # 过滤纯标点噪音（如识别出单个 "."）
        if re.fullmatch(r'[\s.,。，、!！?？…·-]+', s):
            return ''
    if len(s) > 72:
        s = s[:70].rstrip() + '…'
    return s


def _noise(msg):
    for cat, rx in NOISE_RULES:
        if rx.search(msg):
            return cat
    return ''


def _event(msg):
    for rx, title, group, scene, icon, kind in EVENTS:
        m = rx.search(msg)
        if not m:
            continue
        detail = ''
        if group:
            try:
                detail = _clean_detail(m.group(group), kind)
            except Exception:
                detail = ''
        if kind == 'asr' and not detail:
            return '', '', '', ''
        return title, detail, scene, icon
    return '', '', '', ''


def classify(msg, src='', lv=''):
    """把一行日志归类为 story / warn / error / bg。"""
    text = (msg or '').strip()
    out = {'tier': TIER_BG, 'noise': '', 'title': '', 'detail': '',
           'scene': SCENE_SYS, 'icon': 'dot', 'fault': False}
    if not text:
        out['noise'] = 'empty'
        return out

    # 1) 已知噪音：直接折叠到后台层
    cat = _noise(text)
    if cat:
        out['noise'] = cat
        return out

    # 2) 连接中断故障
    if CONN_ERROR.search(text):
        out.update(tier=TIER_ERROR, title='信号走丢啦', detail=text[:110],
                   icon='link', fault=True)
        return out

    # 3) 高光事件表
    title, detail, scene, icon = _event(text)
    if title:
        out.update(tier=TIER_STORY, title=title, detail=detail,
                   scene=scene or SCENE_SYS, icon=icon or 'dot')
        return out

    # 4) 真异常（ERROR 级别）
    if lv in ('ERROR', 'CRITICAL', 'FATAL'):
        out.update(tier=TIER_ERROR, title='哎呀出错啦', detail=text[:110], icon='error')
        return out

    # 5) 按来源模块兜底
    for rx, tier in SRC_TIER:
        if src and rx.search(src):
            out['tier'] = tier
            out['noise'] = 'module'
            return out

    # 6) 剩余按级别：警告给用户看一眼，其余后台
    if lv in ('WARN', 'WARNING'):
        out.update(tier=TIER_WARN, title='小小提醒', detail=text[:110], icon='warn')
        return out

    out['noise'] = 'other'
    return out


def translate(text):
    """兼容旧接口：返回 (短句, 关键值)；非事件行返回 ('', '')。"""
    r = classify(text)
    if r['tier'] in (TIER_STORY, TIER_WARN, TIER_ERROR):
        return r['title'], r['detail']
    return '', ''
