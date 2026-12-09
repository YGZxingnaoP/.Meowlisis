#!/bin/bash
# WT v3.1 GPU 流水线：facts -> 意图(30B) -> 数据集 -> StageA(14B KL) -> verify -> 蒸馏训练 -> 真门禁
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

wait_http() {
  local url=$1
  for _ in $(seq 1 180); do
    if curl -sf -m 3 "$url" > /dev/null; then return 0; fi
    sleep 5
  done
  echo "服务未就绪: $url"; return 1
}

serve_30b() {
  if curl -sf -m 3 http://127.0.0.1:8000/v1/models > /dev/null; then return 0; fi
  nohup "$PY" -m vllm.entrypoints.openai.api_server \
    --model "$TEACHER_GEN" --served-model-name Qwen/Qwen3-30B-A3B \
    --port 8000 --max-model-len 4096 --gpu-memory-utilization 0.92 \
    --max-num-seqs 16 --trust-remote-code > "$BASE/logs/vllm_30b.log" 2>&1 &
  wait_http http://127.0.0.1:8000/v1/models
}

step_facts() {
  cd "$CODE"
  "$PY" -u scripts/tools/extract_game_facts.py --data-dir "$BASE/datasets/real_world/game_data"
  "$PY" -u scripts/tools/crawl_biligame_wiki.py --titles-file scripts/tools/wiki_core_titles.txt \
    --out-dir "$BASE/datasets/wiki_raw" --resume --workers 2 --sleep 0.6 \
    || echo "[warn] wiki 核心页抓取失败（限流），继续用本地数据"
}

step_intents() {
  serve_30b
  cd "$CODE"
  WT_TEACHER_URL=http://127.0.0.1:8000/v1 WT_TEACHER_MODEL=Qwen/Qwen3-30B-A3B \
    WT_WIKI_DIR="$BASE/datasets/wiki_raw" \
    "$PY" -u scripts/tools/gen_wt_v31_intents.py --workers 8 --count 40 --out-dir "$INTENTS"
  pkill -f "vllm.*Qwen3-30B" 2>/dev/null || true
  sleep 5
}

step_dataset() {
  cd "$CODE"
  "$PY" -u scripts/tools/build_wt_v31_dataset.py \
    --data-dir "$BASE/datasets/real_world" --intents-dir "$INTENTS" --out-dir "$DATA"
}

download_14b() {
  if [ ! -f "$TEACHER_KL/config.json" ]; then
    "$PY" - <<'PY'
from modelscope import snapshot_download
snapshot_download("Qwen/Qwen3-14B-AWQ", local_dir="/root/autodl-tmp/meowlisis_v3/models/Qwen3-14B-AWQ")
PY
  fi
}

step_extract() {
  download_14b
  cd "$CODE"
  "$PY" -u train/wt/cloud/train_wt_v3_distill.py --stage extract \
    --data-dir "$DATA" --teacher "$TEACHER_KL" --logits "$LOGITS" --max-length 2048
}

step_verify() {
  cd "$CODE"
  "$PY" -u train/wt/cloud/train_wt_v3_distill.py --stage verify \
    --data-dir "$DATA" --student "$STUDENT" --logits "$LOGITS" --max-length 2048
}

step_train() {
  cd "$CODE"
  "$PY" -u train/wt/cloud/train_wt_v3_distill.py --stage train \
    --data-dir "$DATA" --student "$STUDENT" --logits "$LOGITS" --out "$CKPT" \
    --epochs 3 --batch-size 2 --grad-accum 8 --max-length 2048 --lr 1.2e-4 --lora-r 32 \
    --save-every 500
}

step_gates() {
  cd "$CODE"
  "$PY" -u train/wt/cloud/predict_wt_v3.py --base "$STUDENT" --adapter "$CKPT/final" \
    --data "$DATA/test.jsonl" --out "$CKPT/preds_test_v31.jsonl"
  "$PY" -u train/wt/common/eval_wt_v31_gates.py --preds "$CKPT/preds_test_v31.jsonl" \
    --data-dir "$BASE/datasets/real_world" --report "$CKPT/gates_v31_report.json"
}

case "${1:-}" in
  setup)
    "$PY" -m pip install -U "vllm>=0.11.0" "transformers>=4.55,<5" peft accelerate autoawq
    ;;
  facts) step_facts ;;
  intents) step_intents ;;
  dataset) step_dataset ;;
  extract) step_extract ;;
  verify) step_verify ;;
  train) step_train ;;
  gates) step_gates ;;
  distill_all) step_extract && step_verify && step_train && step_gates ;;
  *) echo "用法: $0 {setup|facts|intents|dataset|extract|verify|train|gates|distill_all}"; exit 1 ;;
esac
