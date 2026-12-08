#!/bin/bash
# WT v3 云端流水线：无卡模式先 download，GPU 模式再跑 intents/dataset/train/predict/gates
set -euo pipefail

BASE=/root/autodl-tmp/meowlisis_v3
CODE=$BASE/code/plugin
PY=/root/miniconda3/bin/python
TEACHER=$BASE/models/Qwen3-30B-A3B-AWQ
STUDENT=$BASE/models/Qwen3-1.7B
INTENTS=$BASE/datasets/wt_v3_intents
DATA=$BASE/datasets/wt_v3_sft
CKPT=$BASE/checkpoints
LOG=$BASE/logs

mkdir -p "$INTENTS" "$DATA" "$CKPT" "$LOG"

wait_http() {
  local url=$1
  for _ in $(seq 1 120); do
    if curl -sf -m 3 "$url" > /dev/null; then return 0; fi
    sleep 5
  done
  echo "服务未就绪: $url"; return 1
}

serve_teacher() {
  if curl -sf -m 3 http://127.0.0.1:8000/v1/models > /dev/null; then
    echo "[skip] 教师服务已在 8000"
    return 0
  fi
  pkill -f "vllm.*Qwen3-30B" 2>/dev/null || true
  sleep 3
  cd "$BASE"
  nohup "$PY" -m vllm.entrypoints.openai.api_server \
    --model "$TEACHER" --served-model-name Qwen/Qwen3-30B-A3B \
    --port 8000 --max-model-len 4096 --gpu-memory-utilization 0.92 \
    --max-num-seqs 16 --trust-remote-code > "$LOG/vllm_30b.log" 2>&1 &
  wait_http http://127.0.0.1:8000/v1/models
}

gen_intents() {
  serve_teacher
  cd "$CODE"
  "$PY" -u scripts/tools/gen_wt_v3_intents.py \
    --base-url http://127.0.0.1:8000/v1 --model Qwen/Qwen3-30B-A3B \
    --npcs-from "$BASE/datasets/real_world" \
    --per-family 3000 --count 40 --workers 10 --out-dir "$INTENTS"
  pkill -f "vllm.*Qwen3-30B" 2>/dev/null || true
  sleep 5
}

build_dataset() {
  cd "$CODE"
  "$PY" -u scripts/tools/build_wt_v3_dataset.py \
    --data-dir "$BASE/datasets/real_world" --intents-dir "$INTENTS" \
    --out-dir "$DATA" --workers 8
}

ensure_student() {
  if [ ! -f "$STUDENT/config.json" ]; then
    "$PY" - <<'PY'
from modelscope import snapshot_download
snapshot_download("Qwen/Qwen3-1.7B", local_dir="/root/autodl-tmp/meowlisis_v3/models/Qwen3-1.7B")
PY
  fi
}

train_student() {
  ensure_student
  cd "$CODE"
  "$PY" -u train/wt/cloud/train_wt_v3_distill.py --stage train \
    --data-dir "$DATA" --student "$STUDENT" --out "$CKPT/wt_v3_lora" \
    --ce-only --epochs 3 --batch-size 2 --grad-accum 8 --max-length 1536 \
    --lr 1.5e-4 --lora-r 32
}

predict_test() {
  cd "$CODE"
  "$PY" -u train/wt/cloud/predict_wt_v3.py --base "$STUDENT" --adapter "$CKPT/wt_v3_lora/final" \
    --data "$DATA/test.jsonl" --out "$CKPT/preds_test.jsonl"
}

gates() {
  cd "$CODE"
  "$PY" -u train/wt/common/eval_wt_v3_gates.py --preds "$CKPT/preds_test.jsonl" \
    --report "$CKPT/gates_report.json"
}

case "${1:-}" in
  download) bash "$BASE/scripts/download_teacher.sh" download ;;
  setup)
    ensure_student
    "$PY" -m pip install -U "vllm>=0.11.0" "transformers>=4.55,<5" peft accelerate
    "$PY" -c "import vllm; print('vllm', vllm.__version__)"
    ;;
  serve) serve_teacher ;;
  intents) gen_intents ;;
  dataset) build_dataset ;;
  train) train_student ;;
  predict) predict_test ;;
  gates) gates ;;
  all) gen_intents; build_dataset; train_student; predict_test; gates ;;
  *) echo "用法: $0 {download|setup|serve|intents|dataset|train|predict|gates|all}"; exit 1 ;;
esac
