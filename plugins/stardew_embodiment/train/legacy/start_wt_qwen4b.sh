#!/bin/bash
# 等 Qwen3-4B-Instruct-2507 下载完成后训练 WorldTranslator（QLoRA）。
set -e
cd /root/autodl-tmp/stardew/plugins/stardew_embodiment
MODEL=artifacts/models/Qwen3-4B-Instruct-2507
for i in $(seq 1 360); do
  n=$(ls "$MODEL"/*.safetensors 2>/dev/null | wc -l)
  if [ -f "$MODEL/config.json" ] && [ "$n" -ge 3 ]; then
    break
  fi
  sleep 10
done
if [ ! -f "$MODEL/config.json" ]; then
  echo "MODEL_MISSING" >> logs/wt_qwen4b.log
  exit 1
fi
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
setsid /root/miniconda3/bin/python train/train_worldtranslator_sft.py \
  --data datasets/real_world/wt/train.jsonl \
  --val-data datasets/real_world/wt/val_holdout_forest.jsonl \
  --base-model "$MODEL" \
  --out artifacts/checkpoints/wt_qwen4b \
  --epochs 1 \
  --batch-size 4 \
  --grad-accum 4 \
  --max-length 3072 \
  --lr 1e-4 \
  > logs/wt_qwen4b.log 2>&1 < /dev/null &
echo "STARTED $(date)" >> logs/wt_qwen4b.log
