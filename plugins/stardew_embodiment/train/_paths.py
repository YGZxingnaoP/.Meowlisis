# -*- coding: utf-8 -*-
"""训练产物统一落点：默认全部留在插件目录内，不再污染主项目根目录。

plugins/stardew_embodiment/artifacts/
├── datasets/     采集出来的 jsonl 数据
└── checkpoints/  训练权重与 ONNX

用 --out/--data 指定别处时只创建被指定的目录，不强行创建默认目录。
"""
from __future__ import annotations

from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]
ARTIFACTS_DIR = PLUGIN_DIR / "artifacts"
DATASETS_DIR = ARTIFACTS_DIR / "datasets"
CHECKPOINTS_DIR = ARTIFACTS_DIR / "checkpoints"


def ensure_dirs(*paths: Path) -> None:
    """创建给定的目录（缺省时创建 artifacts 三个标准目录）。"""
    targets = paths or (ARTIFACTS_DIR, DATASETS_DIR, CHECKPOINTS_DIR)
    for path in targets:
        Path(path).mkdir(parents=True, exist_ok=True)
