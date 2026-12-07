# -*- coding: utf-8 -*-
"""交互注册表覆盖测试：57 工具 / 136 Action / 123 Data 表必须全部有条目。"""
from __future__ import annotations

import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent.execution.action_router import classify_action  # noqa: E402
REG = ROOT / "docs" / "interaction_registry.json"
INV = ROOT / "docs" / "interactions_inventory.json"


def main() -> int:
    reg = json.loads(REG.read_text(encoding="utf-8"))
    inv = json.loads(INV.read_text(encoding="utf-8"))
    tools = reg["tools"]
    actions = reg["actions"]
    data = reg["data"]
    assert len(tools) == len(inv["mod_tools"]) == 57, (len(tools), len(inv["mod_tools"]))
    assert len(actions) == len(inv["tile_interactions"]["prefix_counts"]) == 136
    assert len(data) == 123, len(data)
    for rows, label in ((tools, "tool"), (actions, "action"), (data, "data")):
        ids = [r["id"] for r in rows]
        assert len(ids) == len(set(ids)), f"{label} duplicate id"
        for r in rows:
            assert r.get("status") and r.get("handler"), f"{label} missing status: {r}"
    allowed_tool = {"motion", "executor", "task", "ui_control", "multiplayer_only", "mod_only"}
    allowed_action = {"ui_handler", "travel_handler", "shop_handler", "generic_interact"}
    allowed_data = {"data_handler", "non_interactive", "unmapped"}
    assert all(r["status"] in allowed_tool for r in tools)
    assert all(r["status"] in allowed_action for r in actions)
    assert all(r["status"] in allowed_data for r in data)
    kinds = {classify_action(name): 0 for name in ("Warp", "Shop", "Message", "UnknownThing")}
    for prefix, _count in inv["tile_interactions"]["prefix_counts"]:
        kind = classify_action(prefix)
        assert kind in ("travel", "shop", "ui", "generic_interact"), (prefix, kind)
        kinds[kind] = kinds.get(kind, 0) + 1
    assert not [r for r in actions if r["status"] == "fallback_ui"]
    unmapped = [r["name"] for r in data if r["status"] == "unmapped"]
    assert not unmapped, f"unmapped data: {unmapped}"
    gaps = [r["name"] for r in tools if r["status"] == "mod_only"]
    print("REGISTRY PASS")
    print("tools", reg["summary"]["tools"])
    print("actions", reg["summary"]["actions"])
    print("data", reg["summary"]["data"])
    print("tool gaps", gaps)
    print("action fallback", reg["summary"]["actions"].get("fallback_ui", 0))
    print("router kinds", kinds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
