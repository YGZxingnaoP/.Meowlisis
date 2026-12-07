#!/usr/bin/env bash
# 4090 24G 一键训练入口（真实数据版）。
# 用法：
#   BASE_MODEL=/root/autodl-tmp/models/Qwen3-4B-Instruct-2507 bash train/cloud_4090_setup.sh
#   SKIP_WT=1 bash train/cloud_4090_setup.sh
#   SKIP_MOVE=1 bash train/cloud_4090_setup.sh
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT="$(pwd)"
LOG_DIR="$ROOT/artifacts/logs"
mkdir -p "$LOG_DIR"

BASE_MODEL="${BASE_MODEL:-Qwen/Qwen3-4B-Instruct-2507}"
WT_BATCH="${WT_BATCH:-4}"
WT_ACCUM="${WT_ACCUM:-4}"
WT_LEN="${WT_LEN:-3072}"
WT_EPOCHS="${WT_EPOCHS:-1}"
MOVE_EPISODES="${MOVE_EPISODES:-2000}"
MOVE_EPOCHS="${MOVE_EPOCHS:-12}"
MOVE_DAGGER="${MOVE_DAGGER:-2}"

echo "[1/4] 检查 GPU / Python"
python - <<'PY'
import torch, sys
print("python", sys.version)
print("cuda", torch.cuda.is_available(), torch.cuda.get_device_name(0) if torch.cuda.is_available() else "")
if not torch.cuda.is_available():
    raise SystemExit("CUDA 不可用，停止训练")
PY

echo "[2/4] 安装依赖"
python -m pip install -r requirements.txt

if [ "${SKIP_MOVE:-0}" != "1" ]; then
  echo "[3/4] MoveDecision 真实地图 BC + DAgger"
  cd "$ROOT/train"
  python collect_movedecision_data.py --episodes-per-scenario "$MOVE_EPISODES" \
    2>&1 | tee "$LOG_DIR/collect_movedecision.log"
  python train_movedecision.py \
    --episodes-per-scenario "$MOVE_EPISODES" \
    --epochs "$MOVE_EPOCHS" \
    --dagger-rounds "$MOVE_DAGGER" \
    --out "$ROOT/checkpoints/movedecision" \
    2>&1 | tee "$LOG_DIR/train_movedecision.log"
  cd "$ROOT"
fi

if [ "${SKIP_WT:-0}" != "1" ]; then
  echo "[4/4] WorldTranslator QLoRA"
  python train/train_worldtranslator_sft.py \
    --data datasets/real_world/wt/train.jsonl \
    --val-data datasets/real_world/wt/val_holdout_forest.jsonl \
    --base-model "$BASE_MODEL" \
    --out "$ROOT/checkpoints/worldtranslator_lora" \
    --epochs "$WT_EPOCHS" \
    --batch-size "$WT_BATCH" \
    --grad-accum "$WT_ACCUM" \
    --max-length "$WT_LEN" \
    2>&1 | tee "$LOG_DIR/train_worldtranslator.log"
fi

echo "完成。产物在 $ROOT/checkpoints；日志在 $LOG_DIR"
