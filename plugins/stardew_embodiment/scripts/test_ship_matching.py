# -*- coding: utf-8 -*-
"""回归测试：出货物品匹配（精确优先 + 子串长度≥2 + 工具名过滤）与钓鱼朝向处理。

背景：v3.1 修复中把出货物品匹配从「双向子串」收紧；钓鱼朝向不再回退 WT 的硬编码
dir（传错方向会让 Mod 的“面前没有可钓水面”必然失败），没有实时朝向时交给 Mod 自动选向。
"""
import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.execution.exec_primitives import ExecutorPrimitivesMixin  # noqa: E402

BAG = [
    {"name": "石头", "count": 3, "category": -2},
    {"name": "石英", "count": 1, "category": -2},
    {"name": "木材", "count": 5, "category": -16},
    {"name": "硬木", "count": 2, "category": -16},
    {"name": "斧头", "count": 1, "is_tool": True},
]


class _Fake:
    def _meta(self):
        return {"inventory": BAG}

    def _resolve_ship_items(self, step, args):
        return ExecutorPrimitivesMixin._resolve_ship_items(self, step, args)


class _Step:
    def __init__(self, params=None, intent=""):
        self.params = params or {}
        self.intent_text = intent


def main() -> int:
    f = _Fake()
    cases = [
        ("精确：石头", _Step({"items": ["石头"]}), {}, ["石头"]),
        ("精确：木材", _Step({"item": "木材"}), {}, ["木材"]),
        ("单字'石'不误伤石英", _Step({"items": ["石"]}), {}, ["石"]),
        ("子串≥2：硬木", _Step({"items": ["硬木"]}), {}, ["硬木"]),
        ("WT 回退：item=石英", _Step({}), {"item": "石英"}, ["石英"]),
        ("工具不被选出", _Step({"items": ["斧头"]}), {}, []),
    ]
    ok = 0
    for label, step, args, expect in cases:
        got = f._resolve_ship_items(step, args)
        good = got == expect
        ok += good
        print(f"[{'PASS' if good else 'FAIL'}] {label}: got={got} expect={expect}")

    src = (PLUGIN / "agent" / "execution" / "exec_primitives.py").read_text(encoding="utf-8")
    has_fallback = 'elif args.get("dir") is not None' in src
    print(f"[{'PASS' if not has_fallback else 'FAIL'}] 钓鱼朝向回退分支已移除（无实时朝向时交 Mod 自动选向）")

    total = len(cases) + 1
    passed = ok + (1 if not has_fallback else 0)
    print(f"\n结果：{passed}/{total} 通过")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
