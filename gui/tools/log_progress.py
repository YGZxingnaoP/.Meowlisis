# -*- coding: utf-8 -*-
# gui/tools/log_progress.py
r"""日志中心 · 实时进度与性能遥测模块。

职责：
    1. 画图进度（ComfyUI）：tqdm 步进/百分比/速率/ETA + 主日志阶段行 + 最近完成耗时
    2. SoVITS 语音合成与播报：结合 svc_sovits_*.log 推理行 + 主日志播报片段/字幕/打断
    3. SenseVoice 语音识别：解析 svc_sensevoice_*.log 的加载/聆听/识别中/识别结果与声纹分
    4. 系统性能与内存占用：CPU / 内存 / GPU & 显存（pynvml 零子进程）+ 各子服务 RSS 内存

所有采集都带轻量 TTL 缓存，不会在 1 秒轮询下制造额外开销。
"""

import os
import re
import time
import threading
from datetime import date
from pathlib import Path

try:
    import psutil as _psutil
    _psutil.cpu_percent(interval=None)          # 预热一次，避免首次读出 0.0
except Exception:
    _psutil = None

_NVML_OK = False
_NVML_HANDLE = None
try:
    import pynvml as _pynvml
    _pynvml.nvmlInit()
    _NVML_HANDLE = _pynvml.nvmlDeviceGetHandleByIndex(0)
    _NVML_OK = True
except Exception:
    _pynvml = None

_ANSI = re.compile(
    r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])')
_CTRL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_STAMP = re.compile(r'^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})')

# ---- ComfyUI 画图正则 ----
_TQDM = re.compile(
    r'^\s*(?P<pct>\d{1,3})%\|[^|]*\|\s*(?P<cur>\d+)/(?P<tot>\d+)\s*\['
    r'(?P<el>\d+:\d+(?::\d+)?)<(?P<eta>\?|\d+:\d+(?::\d+)?)\s*,\s*(?P<rate>[\d.?]+)(?P<unit>it/s|s/it)\]')
_COMFY_DONE = re.compile(r'Prompt executed in ([\d.]+)\s*seconds')
_COMFY_GOT = re.compile(r'\bgot prompt\b')
_FLUX_STAGES = [
    (re.compile(r'绘图引擎就绪'), ('画室就绪', 'running')),
    (re.compile(r'画质档位=(\S+?)[（(]'), ('准备画布', 'running')),
    (re.compile(r'法典自检'), ('翻阅画作法典', 'running')),
    (re.compile(r'提示词产出 title=(\S+?)\s'), ('构思完成', 'running')),
    (re.compile(r'任务已提交 clip=(\S+)'), ('送进画室啦', 'running')),
    (re.compile(r'未解析到正向提示词'), ('提示词为空', 'error')),
    (re.compile(r'本次绘画提前结束'), ('绘画提前结束', 'error')),
    (re.compile(r'图像已生成|出图完成|绘制完成'), ('画作完成', 'done')),
]

# ---- SoVITS / TTS 正则 ----
_TTS_SEG = re.compile(r'\[(?P<tid>[0-9a-fA-F-]{8,})\]\s*播放片段\s*(?P<n>\d+)')
_TTS_SUB = re.compile(
    r"'traceid':\s*'(?P<tid>[^']*)'\s*,\s*'chatStatus':\s*'(?P<st>[^']*)'"
    r"(?:\s*,\s*'text':\s*'(?P<tx>.*?)'\s*\})?")
_TTS_INT = re.compile(r'检测到用户开始说话')
_SV_INFER = re.compile(r"Starting Stream inference for text:\s*'(.+?)'")
_SV_MODEL = re.compile(r'Using (?:GPT|SoVITS) model:\s*(.+)$')
_SV_POST = re.compile(r'"POST /tts HTTP/[^"]+"\s*(\d{3})')
_SV_READY = re.compile(r'Uvicorn running on|Application startup complete')

# ---- SenseVoice 识别正则 ----
_ASR_RESULT = re.compile(
    r'识别结果[:：]\s*\[(?P<spk>[^:\]]+):[^:\]]*:(?P<score>[\d.-]+)\]\s*(?P<tx>.+?)\s*\((?P<cost>[\d.]+s)\)')
_ASR_START = re.compile(r'客户端开始说话')
_ASR_TRIGGER = re.compile(r'说话结束，触发识别\s*\((?P<bytes>\d+)\s*bytes')
_ASR_LOAD = re.compile(r'正在加载声纹模型|Loading pretrained params')
_ASR_READY = re.compile(r'SenseVoice WebSocket 服务已启动|声纹模型加载完成')
_ASR_CLIENTS = re.compile(r'当前连接数[:：]\s*(\d+)')

PROG_FRESH = 180
_TELEM_LOCK = threading.Lock()
_TELEM_CACHE = {'ts': 0.0, 'data': None}


def _decode(blob):
    for enc in ('utf-8', 'gbk', 'mbcs'):
        try:
            return blob.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return blob.decode('utf-8', errors='replace')


def _tail_lines(path, nbytes, limit=600):
    try:
        if not path or not path.is_file():
            return [], 0.0
        size = path.stat().st_size
        with open(path, 'rb') as f:
            f.seek(max(0, size - nbytes))
            blob = f.read()
        mtime = path.stat().st_mtime
    except Exception:
        return [], 0.0
    out = []
    for ln in _decode(blob).split('\n'):
        ln = _ANSI.sub('', ln).rstrip('\r')
        if '\r' in ln:
            ln = ln.split('\r')[-1]
        ln = _CTRL.sub('', ln).strip()
        if ln:
            out.append(ln)
    return out[-limit:], mtime


def _epoch_of(ln):
    m = _STAMP.match(ln)
    if not m:
        return 0.0
    try:
        return time.mktime(time.strptime(m.group(1).replace('T', ' '), '%Y-%m-%d %H:%M:%S'))
    except Exception:
        return 0.0


def _hms(sec):
    if sec is None:
        return None
    parts = [int(x) for x in str(sec).split(':')]
    while len(parts) < 3:
        parts.insert(0, 0)
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def _latest_log(base, pat, fallback_rel=''):
    today = date.today().strftime('%Y-%m-%d')
    if '{date}' in pat:
        p = base / pat.format(date=today)
        if p.is_file():
            return p
        cands = sorted(x for x in base.glob(pat.replace('{date}', '*')) if x.is_file())
        if cands:
            return cands[-1]
    elif pat:
        p = base / pat
        if p.is_file():
            return p
    if fallback_rel:
        p = base / fallback_rel
        if p.is_file():
            return p
    return None


def _read_paint(base, main_lines, now, svc_running=None):
    eng_path = _latest_log(base, 'logs/comfy_engine.log')
    eng_lines, eng_mtime = _tail_lines(eng_path, 128 * 1024, 500)

    tq = None
    last_cost = None
    got_after_done = False
    for ln in reversed(eng_lines):
        if last_cost is None:
            mc = _COMFY_DONE.search(ln)
            if mc:
                last_cost = mc.group(1) + 's'
        if tq is None:
            mt = _TQDM.match(ln)
            if mt:
                tq = mt
        if last_cost is None and _COMFY_GOT.search(ln):
            got_after_done = True
        if tq and last_cost:
            break

    stage, detail, s_state, s_age = '', '', '', None
    for ln in reversed(main_lines):
        if 'flux_painter' not in ln:
            continue
        for rx, (txt, st) in _FLUX_STAGES:
            m = rx.search(ln)
            if m:
                stage, s_state = txt, st
                detail = (m.group(1) or '').strip() if m.groups() else ''
                ts = _epoch_of(ln)
                s_age = int(now - ts) if ts else None
                break
        if stage:
            break

    eng_age = int(now - eng_mtime) if eng_mtime else None
    paint = {'state': 'idle', 'age': eng_age, 'running': bool(svc_running), 'last_cost': last_cost or ''}
    if tq and eng_age is not None and eng_age <= PROG_FRESH:
        pct = int(tq.group('pct'))
        is_done = (pct >= 100) and not got_after_done
        paint.update({
            'state': 'done' if is_done else 'running',
            'percent': pct,
            'step': '%s/%s' % (tq.group('cur'), tq.group('tot')),
            'elapsed': _hms(tq.group('el')),
            'eta': _hms(tq.group('eta')) if (tq.group('eta').isdigit() or ':' in tq.group('eta')) else None,
            'rate': tq.group('rate') + tq.group('unit'),
            'stage': stage or ('画作完成' if is_done else '画室绘制中'),
            'detail': detail,
            'age': eng_age,
        })
    elif got_after_done and eng_age is not None and eng_age <= PROG_FRESH:
        paint.update({'state': 'running', 'percent': None, 'stage': '模型装填中', 'detail': detail, 'age': eng_age})
    elif s_state and s_age is not None and s_age <= PROG_FRESH:
        paint.update({'state': s_state, 'stage': stage, 'detail': detail, 'age': s_age,
                      'percent': 100 if s_state == 'done' else None})
    elif s_state == 'error' and s_age is not None and s_age <= 1800:
        paint.update({'state': 'error', 'stage': stage, 'detail': detail, 'age': s_age})
    return paint


def _read_sovits(base, main_lines, now, svc_running=None):
    sv_path = _latest_log(base, 'logs/svc_sovits_{date}.log', 'logs/svc_sovits.log')
    sv_lines, sv_mtime = _tail_lines(sv_path, 96 * 1024, 400)

    model = ''
    last_text = ''
    last_infer_ts = 0.0
    infer_count = 0
    post_ok_idx = -1
    infer_idx = -1
    ready_seen = False

    for idx, ln in enumerate(sv_lines):
        if _SV_READY.search(ln):
            ready_seen = True
        mm = _SV_MODEL.search(ln)
        if mm:
            model = Path(mm.group(1).strip()).stem
        mi = _SV_INFER.search(ln)
        if mi:
            last_text = mi.group(1).strip()
            last_infer_ts = _epoch_of(ln) or sv_mtime
            infer_idx = idx
            infer_count += 1
        mp = _SV_POST.search(ln)
        if mp:
            post_ok_idx = idx

    # 结合主日志里的播报片段、字幕状态、打断
    seg = sub = intr = None
    seg_n = 0
    for ln in reversed(main_lines):
        if sub is None:
            m = _TTS_SUB.search(ln)
            if m:
                sub = (m.group('tid'), m.group('st'), (m.group('tx') or ''), _epoch_of(ln))
                continue
        if seg is None:
            m = _TTS_SEG.search(ln)
            if m:
                seg = (m.group('tid'), int(m.group('n')), _epoch_of(ln))
                continue
        if intr is None and _TTS_INT.search(ln):
            intr = _epoch_of(ln)
            continue
        if sub and seg and intr:
            break
    if seg is not None or sub is not None:
        tid = seg[0] if seg else (sub[0] if sub else '')
        seg_n = sum(1 for ln in main_lines if _TTS_SEG.search(ln) and _TTS_SEG.search(ln).group('tid') == tid)

    sv_age = int(now - last_infer_ts) if last_infer_ts else (int(now - sv_mtime) if sv_mtime else None)
    state = 'idle'
    age = sv_age
    active_text = last_text
    seg_cur = seg[1] if seg else 0

    cands = [x for x in (
        ('intr', intr),
        ('sub', sub[3] if sub else None),
        ('seg', seg[2] if seg else None),
        ('sv', last_infer_ts if last_infer_ts else None),
    ) if x[1]]

    if cands:
        newest = max(cands, key=lambda x: x[1])
        age = max(0, int(now - newest[1]))
        if newest[0] == 'intr' and age <= 120:
            state = 'interrupted'
            active_text = (sub[2] if sub else '') or last_text
        elif newest[0] == 'sv' and age <= 12:
            # 若最近一条是推理开始且晚于 200 OK，则正在流式合成中
            state = 'synth' if (infer_idx > post_ok_idx or age <= 4) else 'done'
        elif newest[0] in ('sub', 'seg') and age <= 180:
            if sub and sub[1] == 'end':
                state = 'done' if age <= 30 else 'idle'
            else:
                state = 'playing'
                active_text = (sub[2] if sub else '') or last_text
        elif age <= 45 and last_text:
            state = 'done'

    if svc_running is False and state == 'idle':
        state = 'offline'
    elif svc_running and not ready_seen and state == 'idle' and sv_age is not None and sv_age <= 30:
        state = 'loading'

    return {
        'state': state,
        'running': bool(svc_running),
        'model': model,
        'text': active_text[:60],
        'seg': seg_cur,
        'total': seg_n,
        'count': infer_count,
        'age': age,
    }


def _read_sensevoice(base, now, svc_running=None):
    asr_path = _latest_log(base, 'logs/svc_sensevoice_{date}.log', 'logs/svc_sensevoice.log')
    lines, mtime = _tail_lines(asr_path, 96 * 1024, 400)

    clients = 0
    speaker = ''
    score = None
    text = ''
    cost = ''
    last_ev = 'idle'
    last_ts = 0.0
    ready = False
    loading = False
    audio_kb = 0.0

    for ln in lines:
        ts = _epoch_of(ln)
        if ts:
            last_ts = ts
        mc = _ASR_CLIENTS.search(ln)
        if mc:
            try:
                clients = int(mc.group(1))
            except Exception:
                pass
        if _ASR_LOAD.search(ln):
            loading = True
            ready = False
        if _ASR_READY.search(ln):
            ready = True
            loading = False
        if _ASR_START.search(ln):
            last_ev = 'listening'
        mt = _ASR_TRIGGER.search(ln)
        if mt:
            last_ev = 'recognizing'
            try:
                audio_kb = round(int(mt.group('bytes')) / 1024.0, 1)
            except Exception:
                audio_kb = 0.0
        mr = _ASR_RESULT.search(ln)
        if mr:
            tx = (mr.group('tx') or '').strip()
            if tx and not re.fullmatch(r'[\s.,。，、!！?？…·-]+', tx):
                text = tx[:60]
                speaker = mr.group('spk')
                try:
                    score = round(float(mr.group('score')), 2)
                except Exception:
                    score = None
                cost = mr.group('cost')
            last_ev = 'done'

    age = max(0, int(now - (mtime or last_ts))) if (mtime or last_ts) else None
    state = 'idle'
    if svc_running is False:
        state = 'offline'
    elif loading and not ready:
        state = 'loading'
    elif age is not None and age <= 15 and last_ev in ('listening', 'recognizing'):
        state = last_ev
    elif age is not None and age <= 90 and last_ev == 'done' and text:
        state = 'done'
    elif svc_running:
        state = 'ready' if (ready or clients > 0) else 'idle'

    return {
        'state': state,
        'running': bool(svc_running),
        'clients': clients,
        'text': text,
        'speaker': speaker if speaker and speaker != 'unknown' else '',
        'score': score,
        'cost': cost,
        'audio_kb': audio_kb,
        'age': age,
    }


def _proc_tree_rss_mb(pid):
    """统计主进程及其直接子进程的常驻内存（MB），覆盖 .bat 启动的 python 子进程。"""
    if _psutil is None or not pid:
        return None
    try:
        p = _psutil.Process(int(pid))
        total = p.memory_info().rss
        for ch in p.children(recursive=True):
            try:
                total += ch.memory_info().rss
            except Exception:
                continue
        return round(total / (1024 * 1024), 1)
    except Exception:
        return None


def _read_gpu():
    if not _NVML_OK or _NVML_HANDLE is None:
        return None
    try:
        name = _pynvml.nvmlDeviceGetName(_NVML_HANDLE)
        if isinstance(name, bytes):
            name = name.decode('utf-8', errors='ignore')
        util = _pynvml.nvmlDeviceGetUtilizationRates(_NVML_HANDLE)
        mem = _pynvml.nvmlDeviceGetMemoryInfo(_NVML_HANDLE)
        try:
            temp = int(_pynvml.nvmlDeviceGetTemperature(_NVML_HANDLE, _pynvml.NVML_TEMPERATURE_GPU))
        except Exception:
            temp = None
        used_mb = round(mem.used / (1024 * 1024))
        total_mb = round(mem.total / (1024 * 1024))
        return {
            'name': str(name).replace('NVIDIA GeForce ', '').replace('NVIDIA ', '').strip(),
            'util': int(util.gpu),
            'vram_used_mb': used_mb,
            'vram_total_mb': total_mb,
            'vram_percent': round(mem.used * 100.0 / max(mem.total, 1), 1),
            'temp': temp,
        }
    except Exception:
        return None


def read_telemetry(svc_states=None, ttl=2.0):
    """系统性能（CPU / RAM / GPU & 显存）+ 各运行中子服务内存占用（带 TTL 缓存）。"""
    now = time.time()
    with _TELEM_LOCK:
        if _TELEM_CACHE['data'] is not None and (now - _TELEM_CACHE['ts']) < ttl:
            return _TELEM_CACHE['data']

    cpu = None
    ram = None
    if _psutil is not None:
        try:
            cpu = {
                'percent': round(float(_psutil.cpu_percent(interval=None)), 1),
                'cores': _psutil.cpu_count(logical=True) or 0,
            }
            vm = _psutil.virtual_memory()
            ram = {
                'used_mb': round(vm.used / (1024 * 1024)),
                'total_mb': round(vm.total / (1024 * 1024)),
                'percent': round(float(vm.percent), 1),
            }
        except Exception:
            pass

    gpu = _read_gpu()
    services = {}
    if isinstance(svc_states, dict):
        for key, st in svc_states.items():
            if not isinstance(st, dict):
                continue
            pid = st.get('pid') or st.get('proc_pid')
            if pid and (st.get('running') or st.get('state') == 'starting'):
                rss = _proc_tree_rss_mb(pid)
                if rss is not None:
                    services[key] = {'rss_mb': rss, 'pid': int(pid)}

    data = {'cpu': cpu, 'ram': ram, 'gpu': gpu, 'services': services, 'ts': int(now)}
    with _TELEM_LOCK:
        _TELEM_CACHE['ts'] = now
        _TELEM_CACHE['data'] = data
    return data


def read_progress(base_dir, svc_states=None):
    """汇总三引擎进度（paint / sovits / sensevoice）与性能遥测。"""
    base = Path(base_dir).resolve()
    now = time.time()
    day_log = base / 'logs' / ('log_%s.txt' % date.today().strftime('%Y-%m-%d'))
    main_lines, _ = _tail_lines(day_log, 256 * 1024, 600)

    def _is_run(k):
        if not isinstance(svc_states, dict) or k not in svc_states:
            return None
        return bool((svc_states.get(k) or {}).get('running'))

    paint = _read_paint(base, main_lines, now, _is_run('painting'))
    sovits = _read_sovits(base, main_lines, now, _is_run('sovits'))
    sensevoice = _read_sensevoice(base, now, _is_run('sensevoice'))
    telemetry = read_telemetry(svc_states=svc_states)

    return {
        'paint': paint,
        'sovits': sovits,
        'tts': sovits,               # 兼容旧键名
        'sensevoice': sensevoice,
        'telemetry': telemetry,
        'ts': int(now),
    }
