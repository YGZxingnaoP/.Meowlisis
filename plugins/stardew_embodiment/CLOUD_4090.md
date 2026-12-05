# 4090 24G 训练准备（真实数据版）

> 当前云端 SSH 密码认证失败；先解决登录，再按本文件执行。
> 需要：新的 `ssh -p ... root@...` 登录指令 + 密码，或在 AutoDL Jupyter 终端把本机公钥加入 `~/.ssh/authorized_keys`。

## 一、上传什么

只传插件目录（不要传 `datasets/real_world/` 和 `checkpoints/`，云端用导出/生成脚本重建更干净）：

```powershell
Compress-Archive -Path D:\.Meowlisis\plugins\stardew_embodiment `
  -DestinationPath $env:TEMP\stardew_embodiment.zip -Force
```

AutoDL 数据盘：

```bash
mkdir -p /root/autodl-tmp/plugins
cd /root/autodl-tmp/plugins && unzip stardew_embodiment.zip
cd stardew_embodiment
```

## 二、数据

本地已经导出：

- `datasets/real_world/maps/`：87 个真实 GameLocation（Farm 80×65、Town 130×110…）
- `datasets/real_world/mines/`：Mine 1-120 真实层
- `datasets/real_world/wt/`：37,890 train / 5,250 val / 5,250 test

云端如果也要重新导出，需要把游戏 Mod 的 `/world/*` 数据传上去；训练只需要 `wt/` 和 `maps/`、`mines/` 的 JSON。

## 三、WorldTranslator QLoRA

```bash
pip install -r requirements.txt
# 云端已有底模时把 --base-model 改成实际路径；默认 Qwen3-4B-Instruct-2507
python train/train_worldtranslator_sft.py \
  --data datasets/real_world/wt/train.jsonl \
  --val-data datasets/real_world/wt/val_holdout_forest.jsonl \
  --base-model <底模路径或 ModelScope 名称> \
  --out checkpoints/worldtranslator_lora \
  --epochs 1
```

- batch 4 / grad-accum 4 / max_length 2560 / bf16 / 4bit QLoRA，4090 约 12–16GB。
- `save_steps=50`，按 Forest `eval_loss` 选最优。
- 每 50 步拿 checkpoint 接回游戏：先用 `/world/location` 快照跑预测，再跑四项门禁；不通过不接真机。

## 四、MoveDecision

小 CNN 不需要 4090，但按你的要求也在这台训练：

```bash
cd plugins/stardew_embodiment/train
python collect_movedecision_data.py --episodes-per-scenario 2000
python train_movedecision.py --episodes-per-scenario 2000 --epochs 12 --dagger-rounds 2
```

- 真实地图池 205 张（87 location + 118 张可站立矿洞）；每局随机起点/目标/障碍。
- 输入 8×21×21；ONNX 导出到 `checkpoints/movedecision/movedecision_2d.onnx`。
- 每轮 DAgger 后记录 rollout 成功率；失败轨迹不进入 BC。

## 五、验收门禁

```bash
python train/train_worldtranslator_sft.py --eval-only \
  --data datasets/real_world/wt/test_holdout_mine.jsonl \
  --predictions outputs/mine_preds.jsonl
```

必须全 PASS：

1. JSON 解析率 ≥ 99.5%
2. 实体/坐标幻觉 = 0%
3. 高相关对象召回 ≥ 95%
4. `target_accessibility == "unknown"` = 100%

## 六、回传

- 必须：`checkpoints/worldtranslator_lora/`、`checkpoints/movedecision/*.onnx`、`logs/*.log`
- 不用回传：`datasets/real_world/`（本地已有）、底模权重
