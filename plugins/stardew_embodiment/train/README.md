# train/ · 训练与采集

按「模型 × 云端/本地」分层。v1/v2 旧脚本已下线（历史上收在 `legacy/`，本次清理已删除）。

```
train/
├── common/_paths.py            训练产物默认落点（artifacts/）
├── md/                         MoveDecision
│   ├── common/                 real_env_2d_v3.py + 真机语义链 eval
│   ├── local/                  collect_movedecision_v3.py（本机采集）
│   └── cloud/                  train_movedecision_v3.py（4090 BC+DAgger+ONNX）
└── wt/                         WorldTranslator
    ├── common/                 eval_wt_v31_gates.py（v3.1 真 validate 门禁）
    ├── local/                  sample_multi_location_wt.py（本机采样）
    └── cloud/                  train_wt_v3_distill.py + predict_wt_v3.py
                                + run_v31_gpu.sh + download_modelscope.py
```

## 常用命令

```powershell
# 本机采集 MD v3（需要 datasets/real_world/maps + mines）
runtime\311\python.exe train\md\local\collect_movedecision_v3.py --episodes-per-scenario 60

# 云端训练 MD v3（4090）
python train/md/cloud/train_movedecision_v3.py --data datasets/movedecision_v3 --epochs 12

# 云端 WT v3.1 纯 SFT / 蒸馏训练
python train/wt/cloud/train_wt_v3_distill.py --stage train \
  --data-dir datasets/wt_v31_sft --student models/Qwen3-1.7B --kl-alpha 0.0 \
  --out checkpoints/wt_v31_sft_lora --epochs 3 --batch-size 1 --grad-accum 16 --max-length 2560

# WT v3.1 全量预测 + 门禁
python train/wt/cloud/predict_wt_v3.py --base models/Qwen3-1.7B --adapter <adapter> \
  --data datasets/wt_v31_sft/test.jsonl --out preds.jsonl --max-length 2560 --batch-size 32
python train/wt/common/eval_wt_v31_gates.py --preds preds.jsonl \
  --data-dir datasets/real_world --report gates_v31_report.json
```

## 说明

- `common/` 里的脚本被 local/cloud 共用，移动后仍按 `__file__` 往上定位插件根目录。
- 大文件（checkpoints/datasets/llama.cpp）不入库；训练产物按 `common/_paths.py` 落到 `artifacts/`。
- **注意**：仓库里的 `train_wt_v3_distill.py` / `predict_wt_v3.py` 是 12/8 快照，缺 `--kl-alpha`、
  `--resume-from`、`--start-step`、`--min-lr`、`--weight-decay` 与 `idx` 行号索引。云端实跑版
  打过硬补丁（见 `checkpoints/wt_v31_lora_cloud/cloud_scripts/`），复现前需先回流。
