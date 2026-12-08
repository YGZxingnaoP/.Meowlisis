#!/bin/bash
# 云端（无卡模式先下模型，GPU 模式再跑）公共路径与下载脚本
set -euo pipefail

BASE=/root/autodl-tmp/meowlisis_v3
MODEL_DIR=$BASE/models/Qwen3-30B-A3B-AWQ
mkdir -p "$BASE"/{models,datasets,checkpoints,logs,scripts,code}

PY=/root/miniconda3/bin/python

if [ "${1:-download}" = "download" ]; then
  if [ -f "$MODEL_DIR/config.json" ]; then
    echo "[skip] $MODEL_DIR 已存在"
  else
    echo "[download] swift/Qwen3-30B-A3B-AWQ -> $MODEL_DIR"
    $PY - <<'PY'
from modelscope import snapshot_download
snapshot_download("swift/Qwen3-30B-A3B-AWQ",
                  local_dir="/root/autodl-tmp/meowlisis_v3/models/Qwen3-30B-A3B-AWQ")
PY
  fi
  du -sh "$MODEL_DIR"
fi
