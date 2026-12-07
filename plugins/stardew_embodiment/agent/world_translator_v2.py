# -*- coding: utf-8 -*-
"""
WorldTranslator v2 服务（6GB 显存友好：Qwen3-1.7B GGUF/LoRA + GBNF / json_schema 约束解码）

职责：
1. 接收主 LLM 的 1 条 MacroPlanStep（含去向不明的 location_hint="unknown"）+ 真实世界紧凑索引；
2. 四态去向解析：exact_local_entity / cross_map_known_entity /
   search_candidates_unknown_location / escalate_to_main_llm；
3. 编排到达后的简单动作原语，压缩环境感知摘要回传主 LLM；
4. 严格物理真值校验，拦截任何编造地点/ID/坐标/越权猜测可达性。

本模块同时是训练数据的标签生成器：`resolve_reference(wt_input)` 是完全确定性的四态接地实现，
训练集用它产出 gold，运行时无模型时也用它兜底，保证训练/推理同一套真值口径。
"""

# 实现已拆分到 agent/grounding/，本文件仅作旧路径兼容 re-export。
from __future__ import annotations

from .grounding.wt_index import GroundedWorldIndex
from .grounding.wt_reference import _has_rod, _out, _tool_set, resolve_reference
from .grounding.wt_schema import (
    WT_V2_JSON_SCHEMA,
    WT_V2_SYSTEM_PROMPT,
    WTv2ValidationReport,
    _clock_int,
    valid_maps_for_input,
)
from .grounding.wt_service import WorldTranslatorV2Service

__all__ = [
    "GroundedWorldIndex",
    "WorldTranslatorV2Service",
    "resolve_reference",
    "valid_maps_for_input",
    "WT_V2_JSON_SCHEMA",
    "WT_V2_SYSTEM_PROMPT",
    "WTv2ValidationReport",
]
