"""删除 Python 源码里的注释行/行尾注释（保留 docstring），用于降低注释密度。

用法：python tools/strip_comments.py <path> [<path> ...]
"""
from __future__ import annotations

import io
import sys
import tokenize
from pathlib import Path

def strip_file(path: Path) -> int:
    src = path.read_text(encoding="utf-8")
    comments = {}
    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.type == tokenize.COMMENT:
            comments[tok.start[0]] = tok.start[1]
    lines = src.splitlines(keepends=True)
    out = []
    for idx, line in enumerate(lines, start=1):
        if idx in comments:
            col = comments[idx]
            before = line[:col]
            if before.strip():
                out.append(before.rstrip() + "\n")
            continue
        out.append(line)
    cleaned = []
    blank = 0
    for line in out:
        if not line.strip():
            blank += 1
            if blank > 1:
                continue
        else:
            blank = 0
        cleaned.append(line)
    path.write_text("".join(cleaned), encoding="utf-8")
    return len(comments)

def main() -> int:
    total = 0
    for raw in sys.argv[1:]:
        path = Path(raw)
        if not path.is_file() or path.suffix != ".py":
            continue
        removed = strip_file(path)
        total += removed
        print(f"{path}: 删除 {removed} 处注释")
    print(f"合计 {total}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
