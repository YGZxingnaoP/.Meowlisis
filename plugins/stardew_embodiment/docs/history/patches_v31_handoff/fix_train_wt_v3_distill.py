#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""patches_v31/fix_train_wt_v3_distill.py
修复 d224ed6 train/wt/cloud/train_wt_v3_distill.py 的两处 P0 阻断 Bug：
  1. L47-48 漏传 enable_thinking=False（与线上 wt_server.py / wt_service.py 模板错位）；
  2. L299 top16_kl 直接把学生从 index 0（System Prompt）开始的 logits 对齐到教师从
     prefix_len-1（Assistant JSON）开始的软标签，开启 Stage A+B 蒸馏会直接训炸。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Tuple

import torch
import torch.nn.functional as F

CRITICAL_KEYS = (
    '"destination_resolution_mode"',
    '"map_name"',
    '"primitive_cmd"',
    '"execution_owner"',
    '"required"',
)
CRITICAL_WEIGHT = 2.5
TOP_K = 16
KL_TEMPERATURE = 2.0
KL_ALPHA = 0.30


def render_qwen3_no_think(tok: Any, messages: List[Dict[str, str]], add_generation_prompt: bool = False) -> str:
    """全链路统一模板渲染：Stage A / Stage B / predict / wt_server 字节级一致。"""
    kw: Dict[str, Any] = {"tokenize": False, "add_generation_prompt": add_generation_prompt}
    tpl = getattr(tok, "chat_template", "") or ""
    if "enable_thinking" in tpl:
        kw["enable_thinking"] = False
    return tok.apply_chat_template(messages, **kw)


def encode_record_v31(tok: Any, messages: List[Dict[str, str]], max_length: int) -> Dict[str, Any]:
    """修复版 assistant-only 编码：强制 enable_thinking=False 并返回精确 prefix_len。"""
    full_text = render_qwen3_no_think(tok, messages, add_generation_prompt=False)
    prefix_text = render_qwen3_no_think(tok, messages[:-1], add_generation_prompt=True)
    enc = tok(full_text, return_offsets_mapping=True, truncation=False, add_special_tokens=False)
    ids = list(enc["input_ids"])
    offsets = list(enc["offset_mapping"])
    prefix_ids = tok(prefix_text, truncation=False, add_special_tokens=False)["input_ids"]
    prefix_len = len(prefix_ids)
    if ids[:prefix_len] != prefix_ids:
        raise RuntimeError(
            "chat template 前缀与完整文本不一致（检查 enable_thinking=False 与 add_special_tokens=False）"
        )
    if len(ids) > max_length:
        if prefix_len >= max_length - 16:
            raise RuntimeError(f"prefix_len={prefix_len} 超过 max_length={max_length}，请调大 max_length")
        ids = ids[:max_length]
        offsets = offsets[:max_length]

    labels = [-100] * prefix_len + ids[prefix_len:]
    assistant_text = full_text[len(prefix_text):]
    key_spans: List[Tuple[int, int]] = []
    for key in CRITICAL_KEYS:
        for m in re.finditer(re.escape(key), assistant_text):
            key_spans.append((m.start(), min(len(assistant_text), m.start() + len(key) + 48)))

    base = len(prefix_text)
    weights: List[float] = []
    for idx, (start, end) in enumerate(offsets):
        if idx < prefix_len:
            weights.append(0.0)
            continue
        rel_start, rel_end = start - base, end - base
        critical = any(rel_end > a and rel_start < b for a, b in key_spans)
        weights.append(CRITICAL_WEIGHT if critical else 1.0)
    return {
        "ids": ids,
        "labels": labels,
        "weights": weights[: len(ids)],
        "prefix_len": prefix_len,
        "assistant_len": len(ids) - prefix_len,
    }


def collate_v31(batch: List[Dict[str, Any]]) -> Dict[str, Any]:
    """透传每条样本的 prefix_len，确保 Stage B KL 逐样本精准切片。"""
    max_len = max(len(b["ids"]) for b in batch)
    bsz = len(batch)
    input_ids = torch.zeros((bsz, max_len), dtype=torch.long)
    labels = torch.full((bsz, max_len), -100, dtype=torch.long)
    weights = torch.zeros((bsz, max_len), dtype=torch.float)
    attn = torch.zeros((bsz, max_len), dtype=torch.long)
    prefix_lens = torch.zeros((bsz,), dtype=torch.long)
    for i, b in enumerate(batch):
        n = len(b["ids"])
        input_ids[i, :n] = torch.tensor(b["ids"], dtype=torch.long)
        labels[i, :n] = torch.tensor(b["labels"], dtype=torch.long)
        weights[i, :n] = torch.tensor(b["weights"], dtype=torch.float)
        attn[i, :n] = 1
        prefix_lens[i] = int(b["prefix_len"])

    teacher_ids = teacher_probs = teacher_mask = None
    if all(b.get("teacher") is not None for b in batch):
        t_max = max(int(b["teacher"]["ids"].shape[0]) for b in batch)
        teacher_ids = torch.zeros((bsz, t_max, TOP_K), dtype=torch.long)
        teacher_probs = torch.zeros((bsz, t_max, TOP_K), dtype=torch.float)
        teacher_mask = torch.zeros((bsz, t_max), dtype=torch.float)
        for i, b in enumerate(batch):
            t = b["teacher"]
            n = min(int(t["ids"].shape[0]), int(b["assistant_len"]))
            teacher_ids[i, :n] = t["ids"][:n].long()
            teacher_probs[i, :n] = t["probs"][:n].float()
            teacher_mask[i, :n] = 1.0

    return {
        "input_ids": input_ids,
        "attention_mask": attn,
        "labels": labels,
        "weights": weights,
        "prefix_lens": prefix_lens,
        "teacher_ids": teacher_ids,
        "teacher_probs": teacher_probs,
        "teacher_mask": teacher_mask,
    }


def aligned_top16_kl(
    student_full_logits: torch.Tensor,
    prefix_lens: torch.Tensor,
    teacher_ids: torch.Tensor,
    teacher_logprobs: torch.Tensor,
    teacher_mask: torch.Tensor,
    temperature: float = KL_TEMPERATURE,
) -> torch.Tensor:
    """修复错位 Bug：按每条样本的 prefix_len - 1 切片学生 assistant 段 logits 与教师 Top-16 逐位对齐。"""
    if teacher_ids is None:
        raise RuntimeError("缺少教师软标签，不能计算 KL 项")
    bsz, full_seq, _ = student_full_logits.shape
    total = torch.zeros((), device=student_full_logits.device)
    denom = torch.zeros((), device=student_full_logits.device)
    chunk = 64

    for b in range(bsz):
        s_start = max(0, int(prefix_lens[b].item()) - 1)
        valid_len = int(teacher_mask[b].sum().item())
        if valid_len <= 0:
            continue
        # 严格对齐：预测第 prefix_len 个 token 用的是位置 prefix_len - 1 的 logits
        avail = min(valid_len, full_seq - 1 - s_start)
        if avail <= 0:
            continue
        s_slice = student_full_logits[b, s_start : s_start + avail, :]
        t_ids = teacher_ids[b, :avail, :]
        t_lp = teacher_logprobs[b, :avail, :]
        for pos in range(0, avail, chunk):
            end = min(avail, pos + chunk)
            s_scaled = s_slice[pos:end, :].float() / temperature
            s_top_lp = torch.gather(F.log_softmax(s_scaled, dim=-1), dim=-1, index=t_ids[pos:end, :])
            # 教师存储的是 Top-16 logprobs，除以 T 再在支持集上归一化构成平滑目标分布
            t_p = F.softmax(t_lp[pos:end, :].float() / temperature, dim=-1)
            kl = torch.sum(t_p * (torch.log(t_p.clamp_min(1e-8)) - s_top_lp), dim=-1)
            total = total + kl.sum()
            denom = denom + (end - pos)

    return total / denom.clamp_min(1.0) * (temperature ** 2)


def verify_teacher_alignment(tok: Any, rows: List[Dict[str, Any]], teacher_cache: Dict[int, Dict[str, torch.Tensor]], max_length: int) -> None:
    """stage_verify 硬单测：确认教师 Top-16 中覆盖了金标准 assistant token，防止错位静默发生。"""
    hit_tokens = 0
    total_tokens = 0
    for idx in range(min(32, len(rows))):
        enc = encode_record_v31(tok, rows[idx]["messages"], max_length)
        t = teacher_cache[idx]
        gold_ids = enc["ids"][enc["prefix_len"] :]
        t_ids = t["ids"]
        n = min(len(gold_ids), int(t_ids.shape[0]))
        for pos in range(n):
            total_tokens += 1
            if gold_ids[pos] in t_ids[pos].tolist():
                hit_tokens += 1
    ratio = hit_tokens / max(1, total_tokens)
    if ratio < 0.85:
        raise SystemExit(
            f"[verify 失败] 教师 Top-16 覆盖金标准 assistant token 仅 {ratio:.2%} (< 85%)，说明索引或模板存在错位！"
        )
    print(f"[verify] 模板 enable_thinking=False 与 KL 位置对齐单测通过（Top-16 命中率 {ratio:.2%}）")
