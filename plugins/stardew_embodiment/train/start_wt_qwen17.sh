#!/bin/bash
# 等 Qwen3-1.7B 下载完成后，用标准文本 Qwen3-1.7B 训练 WorldTranslator。
set -e
cd /root/autodl-tmp/stardew/plugins/stardew_embodiment
MODEL=artifacts/models/Qwen3-1.7B
for i in $(seq 1 180); do
  if [ -f "$MODEL/config.json" ] && ls "$MODEL"/*.safetensors >/dev/null 2>&1; then
    break
  fi
  sleep 10
done
if [ ! -f "$MODEL/config.json" ]; then
  echo "MODEL_MISSING" >> logs/wt_qwen17.log
  exit 1
fi
# 避免上一个 2B 进程残留
pkill -f "base-model artifacts/models/Qwen3.5-2B" 2>/dev/null || true
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
setsid /root/miniconda3/bin/python train/train_worldtranslator_sft.py \
  --data datasets/real_world/wt/train.jsonl \
  --val-data datasets/real_world/wt/val_holdout_forest.jsonl \
  --base-model "$MODEL" \
  --out artifacts/checkpoints/wt_qwen17 \
  --epochs 1 \
  --batch-size 8 \
  --grad-accum 2 \
  --max-length 3072 \
  --lr 1e-4 \
  > logs/wt_qwen17.log 2>&1 < /dev/null &
echo "STARTED $(date)" >> logs/wt_qwen17.log
