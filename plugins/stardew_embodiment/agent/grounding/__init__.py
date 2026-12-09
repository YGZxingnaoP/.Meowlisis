"""WT v3 包入口：只做惰性导出，避免 schemas_v2 与 grounding 的循环导入。"""
from __future__ import annotations

import importlib
from typing import Any

_LAZY = {
    "GroundedWorldIndex": (".wt_index", "GroundedWorldIndex"),
    "WorldTranslatorV3Service": (".wt_service", "WorldTranslatorV3Service"),
    "WorldTranslatorV2Service": (".wt_service", "WorldTranslatorV3Service"),
    "resolve_reference": (".wt_reference", "resolve_reference"),
    "WT_V2_JSON_SCHEMA": (".wt_schema", "WT_V2_JSON_SCHEMA"),
    "WT_V2_SYSTEM_PROMPT": (".wt_schema", "WT_V2_SYSTEM_PROMPT"),
    "WT_V3_SYSTEM_PROMPT": (".wt_schema", "WT_V3_SYSTEM_PROMPT"),
    "WTv2ValidationReport": (".wt_schema", "WTv2ValidationReport"),
    "valid_maps_for_input": (".wt_schema", "valid_maps_for_input"),
}

__all__ = list(_LAZY)


def __getattr__(name: str) -> Any:
    if name not in _LAZY:
        raise AttributeError(name)
    module_name, attr = _LAZY[name]
    return getattr(importlib.import_module(module_name, package=__name__), attr)


def __dir__() -> list:
    return sorted(__all__)
