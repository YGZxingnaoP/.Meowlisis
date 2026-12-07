# -*- coding: utf-8 -*-
"""用 modelscope 多线程下载 Qwen3-1.7B 的 GGUF（Q8_0）。"""
from modelscope.hub.snapshot_download import snapshot_download

path = snapshot_download(
    "Qwen/Qwen3-1.7B-GGUF",
    local_dir=r"D:\.Meowlisis\plugins\stardew_embodiment\checkpoints\Qwen3-1.7B-GGUF",
    allow_patterns=["*.gguf", "*.json", "*.md"],
    max_workers=8,
)
print("done:", path)
