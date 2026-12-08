# -*- coding: utf-8 -*-
"""把多行 docstring 压成一行（def/class/module 下一行交代功能），其余注释另行清除。

用法：python tools/shorten_docstrings.py <path> [...]
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path


def first_line(text: str) -> str:
    for line in str(text).splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def shorten(path: Path) -> int:
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    targets = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", [])
        if not body:
            continue
        stmt = body[0]
        if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Constant):
            continue
        if not isinstance(stmt.value.value, str):
            continue
        if stmt.end_lineno == stmt.lineno and stmt.col_offset > 0:
            continue
        line = first_line(stmt.value.value)
        if not line:
            continue
        targets.append((stmt.lineno, stmt.end_lineno, stmt.col_offset, line))
    if not targets:
        return 0
    lines = src.splitlines(keepends=True)
    removed = 0
    for start, end, col, text in sorted(targets, key=lambda t: -t[0]):
        indent = " " * col
        text = text.replace('"""', "'''")
        lines[start - 1:end] = [f'{indent}"""{text}"""\n']
        removed += end - start
    path.write_text("".join(lines), encoding="utf-8")
    return removed


def main() -> int:
    total = 0
    for raw in sys.argv[1:]:
        path = Path(raw)
        if not path.is_file() or path.suffix != ".py":
            continue
        changed = shorten(path)
        if changed:
            total += changed
            print(f"{path}: 压缩 {changed} 行 docstring")
    print(f"合计压缩 {total} 行")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
