#!/bin/bash
# patches_v31/run_v31_gpu_4090.sh
# RTX 4090 24GB 完整 WT v3.1 流水线：
#   1. 不再全量抓 5260 页 Wiki：仅用本地 Data__*.json + <=85 页核心中文名
#   2. 强师 30B-AWQ 生成 21 子原语绑定情境口语 + 强师自检（废除死关键词过滤）
#   3. 构建 36k 全维度数据集（19 kind / 21 primitive / 4 mode / 30% location_hint / 15-18% 升级）
#   4. Stage A：同词表 Qwen3-14B-AWQ 离线提取 assistant 段 Top-16 软标签（显存 ~12GB，退出即释放）
#   5. verify：强验 enable_thinking=False 模板一致性 + prefix_len 对齐 KL 单测（Top-16 命中 >= 85%）
#   6. Stage B：Qwen3-1.7B LoRA r=32 真蒸馏（0.7 CE + 0.3 aligned_top16_kl，拒绝 --ce-only）
#   7. 真实 WorldTranslatorV3Service.validate_output() + 21 原语全量硬门禁
set -euo pipefail

BASE=/root/autodl-tmp/meowlisis_v3
CODE=$BASE/code/plugin
PY=/root/miniconda3/bin/python
TEACHER_GEN=$BASE/models/Qwen3-30B-A3B-AWQ
TEACHER_KL=$BASE/models/Qwen3-14B-AWQ
STUDENT=$BASE/models/Qwen3-1.7B
INTENTS=$BASE/datasets/wt_v31_intents
DATA=$BASE/datasets/wt_v31_sft
LOGITS=$BASE/artifacts/teacher_14b_top16_v31.pt
CKPT=$BASE/checkpoints/wt_v31_lora

mkdir -p "$INTENTS" "$DATA" "$BASE/artifacts" "$CKPT" "$BASE/logs"

step_facts() {
  cd "$CODE"
  "$PY" -u scripts/tools/extract_game_facts.py --data-dir "$BASE/datasets/real_world/game_data"
  # 仅补抓 <=85 核心中文页，禁止全量 5260 页触发 HTTP 567 限流
  "$PY" -u scripts/tools/crawl_biligame_wiki.py --titles-file scripts/tools/wiki_core_titles.txt --resume --workers 2 --sleep 0.6
}

step_extract_kl() {
  cd "$CODE"
  # 独立进程运行 Qwen3-14B-AWQ，与学生 Qwen3-1.7B 共享 151,936 词表；退出后显存归零
  "$PY" -u train/wt/cloud/train_wt_v3_distill.py --stage extract \
    --data-dir "$DATA" --teacher "$TEACHER_KL" --logits "$LOGITS" --max-length 1536
}

step_verify() {
  cd "$CODE"
  "$PY" -u train/wt/cloud/train_wt_v3_distill.py --stage verify \
    --data-dir "$DATA" --student "$STUDENT" --logits "$LOGITS" --max-length 1536
}

step_train_distill() {
  cd "$CODE"
  # 禁止加 --ce-only；跑修复 prefix_len 对齐后的 0.7 CE + 0.3 KL 蒸馏
  "$PY" -u train/wt/cloud/train_wt_v3_distill.py --stage train \
    --data-dir "$DATA" --student "$STUDENT" --logits "$LOGITS" --out "$CKPT" \
    --epochs 3 --batch-size 2 --grad-accum 8 --max-length 1536 --lr 1.2e-4 --lora-r 32
}

step_eval_gates() {
  cd "$CODE"
  "$PY" -u train/wt/cloud/predict_wt_v3.py --base "$STUDENT" --adapter "$CKPT/final" \
    --data "$DATA/test.jsonl" --out "$CKPT/preds_test_v31.jsonl"
  "$PY" -u patches_v31/predict_and_gate_wt_v31.py \
    --preds "$CKPT/preds_test_v31.jsonl" --data-dir "$BASE/datasets/real_world" \
    --report "$CKPT/gates_v31_report.json"
}

case "${1:-}" in
  facts) step_facts ;;
  extract) step_extract_kl ;;
  verify) step_verify ;;
  train) step_train_distill ;;
  gates) step_eval_gates ;;
  distill_all) step_extract_kl && step_verify && step_train_distill && step_eval_gates ;;
  *) echo "用法: $0 {facts|extract|verify|train|gates|distill_all}"; exit 1 ;;
esac
