# 模型训练与门禁（WT v3.1 / MD v3）

> 训练产物（`checkpoints/`、`datasets/`）不入库，见文末「产物位置」。
> 本文是 `checkpoints/wt_v31_lora_cloud/README.md` 的公开摘要；本机运行训练/复现时以那份为准。

## 一、两个模型分别做什么

| 模型 | 输入 | 输出 | 运行位置 |
|---|---|---|---|
| **WorldTranslator v3.1（WT）** | 一条 MacroPlanStep + 玩家上下文 + 真实世界索引 brief + 本地物体/实体 | 严格 JSON：四态接地、目的地、移动策略、到达原语 | 本地 llama.cpp / transformers，HTTP 8089 |
| **MoveDecision v3（MD）** | 21×21 通行网格（11 通道）+ 8 个 flag | 每步一个移动动作 | 本地 ONNX Runtime，<1 MB |

主 LLM **不直接调用 52 个原语**：它只产出 `MacroPlanStep`，WT 负责“去哪个地图、哪个坐标、做什么原语”，MD 负责“怎么走过去”，执行器落真实游戏操作。这样主 LLM 每步不需要看整张地图，也不需要每个动作都调用一次 API。

## 二、WT v3.1：Qwen3-1.7B + LoRA（纯 SFT）

- 基座：`Qwen3-1.7B`（Apache-2.0）
- 适配：LoRA `r=32 / alpha=64 / 7 个 target module`，可训练 **34,865,152** 参数（占基座 1.99%）
- 训练：**纯 SFT**（`KL_ALPHA=0`），只在 assistant 段算加权交叉熵
- 起点：第一轮纯 SFT 的 `step_1500`，续训 2 epoch；`val_ce` 0.0112 → **0.0105**
- 数据：**36,220** 条合成意图（train 25,358 / val 5,438 / test 5,424），20 个可执行原语 + `none`、18 类 target_hint、25 个子任务场景；测试集含 **从未进训练集的留出地图**（如 `SkullCave`）
- 推理：llama.cpp + Q8_0 基座 GGUF + LoRA GGUF；生产开启 JSON Schema 约束解码

### 门禁（5,424 条真实测试集）

| 指标 | 实测 | 门槛 | |
|---|---|---|---|
| `passed` | **true** | true | ✅ |
| JSON 合法率 | **1.0** | =100% | ✅ |
| 真实 `validate_output` 通过率 | **0.995** | ≥99.5% | ✅ |
| `location_hint` 服从率 | **0.9846** | ≥98% | ✅ |
| 升级精确率 / 召回率 | **1.0 / 1.0** | ≥0.92 | ✅ |
| `search_candidates` F1 | **1.0** | ≥0.90 | ✅ |
| 12 动作族最小 F1 | **1.0** | 0.90–0.95 | ✅ |
| 21 本地原语最小 F1 | **1.0** | ≥0.88 | ✅ |
| `failures` | **[]** | 空 | ✅ |

剩余 27 条（0.5%）真实错误：23 条 `SkullCave` 退化成 `Mine`（留出地图同框竞争），4 条坐标越界；都会被插件侧 `validate_output` 硬校验拦下并交主 LLM，不会乱走。

### 复现（云端 4090）

```bash
# 续训（纯 SFT，2 epoch；详见 train/README.md）
python train/wt/cloud/train_wt_v3_distill.py --stage train \
  --data-dir datasets/wt_v31_sft --student models/Qwen3-1.7B \
  --kl-alpha 0.0 --resume-from checkpoints/wt_v31_sft_lora/step_1500 --start-step 1584 \
  --out checkpoints/wt_v31_sft_lora_r2 --epochs 2 \
  --batch-size 1 --grad-accum 16 --max-length 2560 \
  --lr 1.2e-4 --min-lr 1e-5 --weight-decay 0.01 --lora-r 32 --save-every 500

# 全量预测 + 门禁
python train/wt/cloud/predict_wt_v3.py --base models/Qwen3-1.7B \
  --adapter checkpoints/wt_v31_sft_lora_r2/final \
  --data datasets/wt_v31_sft/test.jsonl --out preds_test_v31.jsonl \
  --max-length 2560 --batch-size 32 --max-new-tokens 512
python train/wt/common/eval_wt_v31_gates.py --preds preds_test_v31.jsonl \
  --data-dir datasets/real_world --report gates_v31_report.json
```

耗时参考：续训 2 epoch ≈ 2 h；5,424 条预测 ≈ 45 min；门禁 ≈ 2 min。

> **注意**：仓库里的 `train_wt_v3_distill.py` / `predict_wt_v3.py` 是 12/8 快照，缺 `--kl-alpha`、`--resume-from`、`--start-step`、`--min-lr`、`--weight-decay` 与 `idx` 行号索引；云端实跑版补丁在 `checkpoints/wt_v31_lora_cloud/cloud_scripts/`，复现前需先回流。

## 三、MoveDecision v3：11 通道 CNN + BC/DAgger

- 观测：以玩家为中心的 **21×21** 网格，11 个通道（可走、传送、门、水、障碍、授权破坏、实体、目标、路径、危险、边界等）+ 8 个 flag
- 训练：行为克隆 + DAgger 在线修正，三类反稀释（静态路径 / 动态障碍 / 传送到点）
- 数据：7 类场景 × 400 episode（static_path / dynamic_obstacle / entity_tracking / authorized_break / map_recovery / portal_approach_and_enter / portal_avoidance_transit）
- 导出：PyTorch → ONNX，**约 0.38 MB**；无模型时执行器拒绝走路（不再回退 Mod 内部 A*）
- 验收：21–50 格纯模型自主率 ≥85%、违规破障 = 0、误踩非目标 Warp = 0

```powershell
# 本机采集（需要 datasets/real_world/maps + mines）
runtime\311\python.exe train\md\local\collect_movedecision_v3.py --episodes-per-scenario 60

# 云端训练 + 导出 ONNX
python train/md/cloud/train_movedecision_v3.py --data datasets/movedecision_v3 --epochs 12
```

## 四、数据管线（受保护，勿随意重跑）

```
游戏内 Mod 只读导出 → datasets/real_world/（maps / mines / fishing_spots / world_graph / npcs_and_pets）
        ↓ scripts/tools/extract_game_facts.py（游戏数据真值）
        ↓ scripts/tools/gen_wt_v31_intents.py（合成意图）
        ↓ scripts/tools/build_wt_v31_dataset.py（四态标签 + 原语） → datasets/wt_v31_sft/
```

```powershell
runtime\311\python.exe plugins\stardew_embodiment\scripts\tools\export_real_world.py --only-locations --force
runtime\311\python.exe plugins\stardew_embodiment\scripts\tools\export_mines.py --start 1 --end 150
runtime\311\python.exe plugins\stardew_embodiment\scripts\tools\extract_game_facts.py
runtime\311\python.exe plugins\stardew_embodiment\scripts\tools\gen_wt_v31_intents.py --workers 8 --count 40 --out-dir <intents>
runtime\311\python.exe plugins\stardew_embodiment\scripts\tools\build_wt_v31_dataset.py --data-dir <real_world> --intents-dir <intents> --out-dir <sft>
```

## 五、产物位置（均已在 `.gitignore` 中排除）

| 产物 | 路径 | 体积参考 |
|---|---|---|
| WT LoRA adapter | `checkpoints/wt_v31_lora_cloud/model/wt_v31_sft_final/` | 133 MB |
| WT LoRA GGUF | `checkpoints/wt_v31_lora_cloud/model/wt31-lora.gguf` | 133 MB |
| 基座 Qwen3-1.7B GGUF（Q8_0） | `checkpoints/Qwen3-1.7B-GGUF/` | 1.75 GB |
| MD v3 ONNX | `checkpoints/movedecision_v3/movedecision_2d.onnx` | 0.38 MB |
| 门禁报告 / 预测 | `checkpoints/wt_v31_lora_cloud/results/` | ~25 MB |
| 真实世界导出 | `datasets/real_world/` | ~353 MB |

模型权重是否公开到 HuggingFace，见插件 README 的「模型权重与开源」一节的建议。
