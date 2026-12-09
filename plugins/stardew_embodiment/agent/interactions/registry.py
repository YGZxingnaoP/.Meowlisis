"""运行时交互注册表：读取 docs/interaction_registry.json，供 tool_call 校验。"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "docs" / "interaction_registry.json"
LEGACY_REGISTRY = ROOT / "docs" / "history" / "interaction_registry.json"

@lru_cache(maxsize=1)
def registry() -> Dict[str, Any]:
    for path in (REGISTRY, LEGACY_REGISTRY):
        if path.is_file():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
    return {"tools": [], "actions": [], "data": []}

@lru_cache(maxsize=1)
def tools() -> Dict[str, Dict[str, Any]]:
    return {str(r.get("name")): r for r in (registry().get("tools") or [])}

@lru_cache(maxsize=1)
def actions() -> Dict[str, Dict[str, Any]]:
    return {str(r.get("name")): r for r in (registry().get("actions") or [])}

@lru_cache(maxsize=1)
def data_tables() -> Dict[str, Dict[str, Any]]:
    return {str(r.get("name")): r for r in (registry().get("data") or [])}

def get_tool(name: str) -> Optional[Dict[str, Any]]:
    return tools().get(str(name or "").strip())

def get_action(prefix: str) -> Optional[Dict[str, Any]]:
    return actions().get(str(prefix or "").strip())

def get_data(name: str) -> Optional[Dict[str, Any]]:
    return data_tables().get(str(name or "").strip())

def summary() -> Dict[str, int]:
    return {"tools": len(tools()), "actions": len(actions()), "data": len(data_tables())}
