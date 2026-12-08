"""WorldTranslator v3 拆分实现包：taxonomy / schema / index / reference / service。"""
from __future__ import annotations

from .wt_index import GroundedWorldIndex
from .wt_reference import resolve_reference
from .wt_schema import (
    WT_V2_JSON_SCHEMA,
    WT_V2_SYSTEM_PROMPT,
    WT_V3_SYSTEM_PROMPT,
    WTv2ValidationReport,
    valid_maps_for_input,
)
from .wt_service import WorldTranslatorV3Service

WorldTranslatorV2Service = WorldTranslatorV3Service

__all__ = [
    "GroundedWorldIndex",
    "WorldTranslatorV3Service",
    "WorldTranslatorV2Service",
    "resolve_reference",
    "valid_maps_for_input",
    "WT_V2_JSON_SCHEMA",
    "WT_V2_SYSTEM_PROMPT",
    "WT_V3_SYSTEM_PROMPT",
    "WTv2ValidationReport",
]
