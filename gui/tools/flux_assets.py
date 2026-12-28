# -*- coding: utf-8 -*-
"""ComfyUI 模型与 LoRA 资源扫描与家族识别（纯标准库，只读 safetensors 文件头）。

分层判定优先级（由高到低）：
  1. 张量键名 + 维度指纹（最稳健，即使文件名与 metadata 被剥离也可准确区分 Anima / MOSS）
  2. __metadata__ 元数据（ss_base_model_version / modelspec.architecture / ss_architecture 等）
  3. 文件名关键词兜底（moss / anima / miaomiao）
  4. 仍无法确认时标记为 unknown，绝不强行二选一

不修改磁盘文件；[Anima] / [Moss] / [未知] 仅作为前端展示的虚拟前缀返回。
"""
import json
import os
import re
import struct
import threading
import time
from pathlib import Path

import yaml
from flask import jsonify, request

_CACHE_LOCK = threading.Lock()
_HEADER_CACHE = {}  # abs_path -> ((size, mtime_ns), parsed_dict)

_MOSS_FFN_DOWN_RE = re.compile(r"(?:^|[._])layers[._]\d+[._]proj[._]ffn[._]down(?:\.|$)")
_MOSS_FFN_UP_RE = re.compile(r"(?:^|[._])layers[._]\d+[._]proj[._]ffn[._]up[._]gate(?:\.|$)")
_ANIMA_CROSS_RE = re.compile(
    r"(?:^|[._])blocks[._]\d+[._]cross[._]attn[._](?:q|k|v|output)[._]proj(?:\.|$)"
)
_ANIMA_ADALN_RE = re.compile(
    r"(?:^|[._])blocks[._]\d+[._]adaln[._]modulation[._]cross[._]attn(?:[._]\d+)?(?:\.|$)"
)
_MOSS_PREFIX_RE = re.compile(r"^\s*\[(?:moss|anima|未知|unknown)\]\s*", re.IGNORECASE)
_META_FAMILY_KEYS = (
    "ss_base_model_version",
    "modelspec.architecture",
    "ss_architecture",
    "ypuddin.family",
    "ss_network_module",
    "ss_sd_model_name",
    "modelspec.implementation",
    "ss_output_name",
    "modelspec.title",
)
_MAX_HEADER_BYTES = 32 * 1024 * 1024
_MIN_MODEL_BYTES = 64 * 1024

FAMILY_PREFIX = {
    "anima": "[Anima]",
    "moss": "[Moss]",
    "unknown": "[未知]",
}


def _strip_known_prefix(name: str) -> str:
    return _MOSS_PREFIX_RE.sub("", str(name or "").strip())


def _read_safetensors_header(path: Path) -> dict:
    """只读取文件头 8 字节长度 + JSON 元数据，不加载权重本体。"""
    with open(path, "rb") as fp:
        raw_len = fp.read(8)
        if len(raw_len) < 8:
            return {}
        header_len = struct.unpack("<Q", raw_len)[0]
        if header_len <= 0 or header_len > _MAX_HEADER_BYTES:
            return {}
        raw = fp.read(header_len)
        if len(raw) < header_len:
            return {}
    return json.loads(raw.decode("utf-8"))


def _shape_has_pair(shape, a: int, b: int) -> bool:
    return isinstance(shape, list) and (a in shape or b in shape)


def _detect_arch(keys) -> str:
    has_lokr = any(".lokr_w1" in k or ".lokr_w2" in k for k in keys)
    if has_lokr:
        return "lokr"
    if any(".hada_w1" in k for k in keys):
        return "loha"
    if any(".dora_scale" in k for k in keys):
        return "dora"
    return "lora"


def _detect_family_from_header(header: dict, filename: str):
    """返回 (family, confidence, reason)。"""
    keys = [k for k in header.keys() if k != "__metadata__"]
    meta = header.get("__metadata__") or {}

    # 1. 张量键名 + 形状指纹
    for k in keys:
        norm = k
        for pfx in ("diffusion_model.", "lora_unet_", "transformer."):
            if norm.startswith(pfx):
                norm = norm[len(pfx):]
                break
        if _MOSS_FFN_DOWN_RE.search(norm):
            shape = (header.get(k) or {}).get("shape")
            if not isinstance(shape, list) or not shape or _shape_has_pair(shape, 8192, 3072):
                return "moss", "high", "tensor:layers.proj.ffn_down (8192→3072)"
        if _MOSS_FFN_UP_RE.search(norm):
            shape = (header.get(k) or {}).get("shape")
            if not isinstance(shape, list) or not shape or _shape_has_pair(shape, 3072, 16384):
                return "moss", "high", "tensor:layers.proj.ffn_up_gate (3072→16384)"

    for k in keys:
        norm = k
        for pfx in ("diffusion_model.", "lora_unet_", "transformer."):
            if norm.startswith(pfx):
                norm = norm[len(pfx):]
                break
        if _ANIMA_CROSS_RE.search(norm):
            return "anima", "high", "tensor:blocks.cross_attn"
        if _ANIMA_ADALN_RE.search(norm):
            return "anima", "high", "tensor:blocks.adaln_modulation_cross_attn"

    # 2. __metadata__ 元数据 clues
    for mk in _META_FAMILY_KEYS:
        val = str(meta.get(mk) or "").strip()
        if not val:
            continue
        low = val.lower()
        if "moss" in low:
            return "moss", "medium", f"meta:{mk}={val[:48]}"
        if "anima" in low or "miaomiao" in low:
            return "anima", "medium", f"meta:{mk}={val[:48]}"

    # 3. 文件名启发式兜底
    low_name = str(filename or "").lower()
    if "moss" in low_name:
        return "moss", "low", "name:contains 'moss'"
    if "anima" in low_name or "miaomiao" in low_name:
        return "anima", "low", "name:contains 'anima'"

    return "unknown", "none", "unmatched"


KNOWN_TRIGGERS = (
    ("blue-archive-style", "weilandanganstyle, anime screenshot, Blue Archive style"),
    ("szcb911", "@szcb911style"),
    ("kzmynon", "kzmynon"),
    ("moss_whale", "moss_whalegirl"),
    ("wangzhe", "wangzhe"),
    ("maliker", "maliker"),
)


def _extract_suggested_triggers(meta: dict, filename: str = "") -> list:
    """从 modelspec.trigger_phrase / ss_tag_frequency 提取建议触发词，缺失时按已知映射兜底。"""
    out = []

    def _push(word):
        w = str(word or "").strip()
        if not w or len(w) > 80:
            return
        if w not in out:
            out.append(w)

    tp = str(meta.get("modelspec.trigger_phrase") or "").strip()
    if tp:
        for part in re.split(r"[,，;\n]+", tp):
            _push(part)

    raw_freq = meta.get("ss_tag_frequency")
    if isinstance(raw_freq, str) and raw_freq.strip():
        try:
            freq_obj = json.loads(raw_freq)
            counts = {}
            if isinstance(freq_obj, dict):
                for bucket in freq_obj.values():
                    if not isinstance(bucket, dict):
                        continue
                    for tag, n in bucket.items():
                        t = str(tag or "").strip()
                        if not t or len(t) > 40:
                            continue
                        try:
                            counts[t] = counts.get(t, 0) + int(n)
                        except (TypeError, ValueError):
                            continue
            ranked = sorted(counts.items(), key=lambda x: (-x[1], not x[0].startswith("@"), len(x[0])))
            for tag, _n in ranked:
                if tag.startswith("@"):
                    _push(tag)
                if len(out) >= 3:
                    break
            if not out and len(ranked) == 1:
                _push(ranked[0][0])
        except Exception:
            pass

    if not out and filename:
        low = str(filename).lower()
        for kw, trig in KNOWN_TRIGGERS:
            if kw in low:
                _push(trig)
                break
    return out[:3]


def _inspect_lora(path: Path, rel_name: str, force: bool = False) -> dict:
    st = path.stat()
    sig = (st.st_size, st.st_mtime_ns)
    key = str(path.resolve())
    if not force:
        with _CACHE_LOCK:
            cached = _HEADER_CACHE.get(key)
            if cached and cached[0] == sig:
                return dict(cached[1])

    header = {}
    parse_err = ""
    try:
        header = _read_safetensors_header(path)
    except Exception as exc:
        parse_err = str(exc)

    meta = header.get("__metadata__") or {}
    tkeys = [k for k in header.keys() if k != "__metadata__"]
    family, confidence, reason = _detect_family_from_header(header, rel_name)
    if parse_err and family == "unknown":
        reason = f"header_error:{parse_err[:40]}"

    low_name = rel_name.lower()
    is_dmd = bool(re.search(r"(?:^|[-_\s])(?:dmd|8[-_\s]?steps?|distill)(?:[-_\s.]|$)", low_name))
    is_slider = "slider" in low_name
    prefix = FAMILY_PREFIX.get(family, "[未知]")
    clean_name = _strip_known_prefix(rel_name)
    info = {
        "name": rel_name,
        "display_name": f"{prefix} {clean_name}",
        "family": family,
        "prefix": prefix,
        "confidence": confidence,
        "reason": reason,
        "arch": _detect_arch(tkeys) if tkeys else "unknown",
        "is_dmd": is_dmd,
        "is_slider": is_slider,
        "suggested_strength": 0.7 if is_dmd else (0.3 if is_slider else 0.8),
        "suggested_triggers": _extract_suggested_triggers(meta, rel_name),
        "size_mb": round(st.st_size / (1024 * 1024), 1),
        "tensor_count": len(tkeys),
    }
    with _CACHE_LOCK:
        _HEADER_CACHE[key] = (sig, dict(info))
    return info


def _inspect_model(path: Path, rel_name: str) -> dict:
    st = path.stat()
    low = rel_name.lower()
    if "moss" in low:
        family, reason = "moss", "name:contains 'moss'"
    elif "anima" in low or "miaomiao" in low:
        family, reason = "anima", "name:contains 'anima'"
    else:
        family, reason = "unknown", "unmatched"
    prefix = FAMILY_PREFIX.get(family, "[未知]")
    return {
        "name": rel_name,
        "display_name": f"{prefix} {_strip_known_prefix(rel_name)}",
        "family": family,
        "prefix": prefix,
        "reason": reason,
        "size_mb": round(st.st_size / (1024 * 1024), 1),
    }


def _resolve_comfy_dir(base_dir: Path) -> Path:
    cfg_path = base_dir / "config.yml"
    comfy_rel = ".vendor/.ComfyNode"
    try:
        if cfg_path.exists():
            data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            comfy_rel = ((data.get("flux_painter") or {}).get("comfy") or {}).get("comfy_node_dir") or comfy_rel
    except Exception:
        pass
    p = Path(str(comfy_rel))
    return p if p.is_absolute() else (base_dir / p)


def scan_flux_assets(base_dir: Path, force: bool = False) -> dict:
    comfy_dir = _resolve_comfy_dir(base_dir)
    models_dir = comfy_dir / "models" / "diffusion_models"
    loras_dir = comfy_dir / "models" / "loras"

    models = []
    if models_dir.is_dir():
        for p in sorted(models_dir.rglob("*.safetensors")):
            try:
                if p.stat().st_size < _MIN_MODEL_BYTES:
                    continue
                rel = str(p.relative_to(models_dir)).replace("\\", "/")
                models.append(_inspect_model(p, rel))
            except OSError:
                continue

    loras = []
    if loras_dir.is_dir():
        for p in sorted(loras_dir.rglob("*.safetensors")):
            try:
                if p.stat().st_size < _MIN_MODEL_BYTES:
                    continue
                rel = str(p.relative_to(loras_dir)).replace("\\", "/")
                loras.append(_inspect_lora(p, rel, force=force))
            except OSError:
                continue

    order = {"moss": 0, "anima": 1, "unknown": 2}
    loras.sort(key=lambda x: (order.get(x["family"], 9), x["is_dmd"], x["name"].lower()))
    models.sort(key=lambda x: (order.get(x["family"], 9), x["name"].lower()))

    return {
        "ok": True,
        "models": models,
        "loras": loras,
        "models_dir": str(models_dir),
        "loras_dir": str(loras_dir),
        "scanned_at": int(time.time()),
    }


def register(app, base_dir: Path):
    """向 config_gui Flask app 注册 /api/flux_assets 端点。"""
    @app.route("/api/flux_assets", methods=["GET"])
    def get_flux_assets():
        force = str(request.args.get("force", "")).lower() in ("1", "true", "yes")
        try:
            return jsonify(scan_flux_assets(base_dir, force=force))
        except Exception as exc:
            return jsonify({"ok": False, "message": str(exc), "models": [], "loras": []}), 500
