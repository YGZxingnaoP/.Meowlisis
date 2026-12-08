"""WorldTranslator v3 旧路径兼容 re-export。"""
from __future__ import annotations

from .grounding.wt_index import GroundedWorldIndex
from .grounding.wt_reference import resolve_reference
from .grounding.wt_schema import (
    WT_V2_JSON_SCHEMA,
    WT_V2_SYSTEM_PROMPT,
    WT_V3_SYSTEM_PROMPT,
    WTv2ValidationReport,
    _clock_int,
    valid_maps_for_input,
)
from .grounding.wt_service import WorldTranslatorV3Service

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
