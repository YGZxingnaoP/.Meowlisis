# 给训练执行者（DeepSeek）的保姆级改错手册

> **核心诊断**：你现在正在跑的 `WorldTranslator (Qwen3.5-2B LoRA)` 有 **3 个致命训练错误**，`MoveDecision` 的 **100% (125/125)** 是玩具地图的虚假高分。按下面步骤逐条照做，不要自己加戏！

---

## 第一步：立刻止损当前正在跑的 1125 步单存档训练

1. **为什么不能继续傻等到 1125 步？**
   - 你 6000 条样本全来自 `Test_453649310` 这一个农场存档，`reason` 又全是死模板，所以 **step 40 loss 就砸到 0.2276**——模型不是学会了筛选，而是在死背 `Farm:22:9:4` 和 `味噌`！
   - 跑完 1125 步（1.8 小时）只会得到一个**严重过拟合农场模板、一进矿洞/森林就瞎编或漏招的废权重**。
2. **正确动作**：
   - 最多等到 **step 200** 的第一个 checkpoint 落盘后，**立刻停掉本次训练**，拿 `step-200` 去跑留出测试集（`Mine` / `Forest`）看一眼基线有多惨，然后立刻按第二步换数据重训！

---

## 第二步：重做 WorldTranslator 数据集（严禁只采农场、严禁训完才切验证集！）

你原汇报里说 *“现在没有留出验证集，评测阶段再改成按位置留出”* —— **大错特错！**
训练时没有 `eval_dataset`，你根本不知道第几步开始过拟合！必须**训练前就按地图切死**：

- **训练集 (`train_6locs.jsonl`)**：`Farm` / `Town` / `Mountain` / `Beach` / `BusStop` / `Greenhouse`（6 张地图，3600 条足够，质量远胜单农场 6000 条）
- **验证集 (`val_holdout_forest.jsonl`)**：整张 `Forest`（煤矿森林，400 条，**训练期每 50 步算 `eval_loss` 自动选最优 checkpoint**）
- **终测集 (`test_holdout_mine.jsonl`)**：整张 `Mine`（矿洞，400 条，**绝对不参与训练和调参，只用来跑上线 4 项硬门禁**）

直接运行新脚本一键生成并自动做防泄露审计：
```bash
python train/sample_multi_location_wt.py --out datasets/wt_multiloc --train-count 3600 --val-count 400 --test-count 400
```

**如果你还要叠加真实游戏存档数据**：
- 必须用 `augment_real_snapshot()` 做 **坐标随机平移 + ID 加盐**，而且真实矿洞/森林快照只能进 `test/val`，绝不能混进 `train`！

---

## 第三步：用抗过拟合超参重训 WorldTranslator LoRA（只需 ~15 分钟，别跑 1.8 小时！）

把你训练脚本里的 `SFTConfig` / `LoraConfig` 按下面 **逐项改掉**：

1. **降轮数 & 降学习率**：
   - `num_train_epochs=1`（或者 `max_steps=300`，3600 条 / bs=16 ≈ 225 步，1 个 epoch 足够学通结构与筛选逻辑！）
   - `learning_rate=1e-4`（别用 `2e-4` 或更高，2B 模型在小模板集上极易过拟合）
   - `weight_decay=0.05`、`lora_dropout=0.1`（增大正则化）
2. **必须挂载留出验证集 + 自动早停选最优**：
   - `eval_dataset = load_dataset("json", data_files="datasets/wt_multiloc/val_holdout_forest.jsonl", split="train")`
   - `eval_strategy="steps"`, `eval_steps=50`, `save_strategy="steps"`, `save_steps=50`
   - `load_best_model_at_end=True`, `metric_for_best_model="eval_loss"`, `greater_is_better=False`
3. **盯住两条曲线**：
   - 当 `train_loss` 继续下降、但 `Forest` 上的 `eval_loss` 开始反弹上升的那一步，就是最佳 checkpoint！
4. **上线 4 项硬门禁必须在 `test_holdout_mine.jsonl` 上跑**（严禁用训练集自评自嗨）：
   ```bash
   python train/train_worldtranslator_sft.py --eval-only \
     --data datasets/wt_multiloc/test_holdout_mine.jsonl \
     --predictions outputs/mine_preds.jsonl
   ```
   必须同时满足：`JSON 解析 >= 99.5%`、`幻觉率 == 0%`、`Recall >= 95%`、`accessibility=unknown == 100%`。

---

## 第四步：治好 MoveDecision 的「玩具地图假 100%」

你那份 **100.0% (125/125)** 是因为旧模拟地图太简单（14x10 直墙），一上真实 80x65 农场或带 U 形死胡同的矿洞/小镇就会鬼畜卡死。立刻做两件事：

1. **接入 `train/complex_map_generator.py` 的 6 类真实星露谷地形**：
   - `farm_fenced_plots`（围栏农田 + 1 格木门）
   - `mine_cavern_chokepoints`（多洞室 + 窄走廊 + 50/50 绕路/破障 + 巡逻史莱姆）
   - `town_buildings_plaza`（建筑群 + 花坛 + 3 名移动 NPC）
   - `forest_river_bridges`（S 形河流 + 窄木桥 + 密林）
   - `u_trap_culdesac`（深 U 形死胡同——**专治贪心 2D CNN 卡死！**）
   - `indoor_rooms_doorways`（多房间 1 格门洞）
2. **把输入改成固定 `21x21` 自我中心滑动窗口（`extract_ego_window`）**：
   - 真实农场是 80x65，小镇是 120x110；直接喂整图给 2D CNN 会尺寸爆炸或特征稀释。
   - 训练和推理统一调用 `extract_ego_window(grid, player_pos, target_pos, window_size=21)`，玩家永远居中，视野外目标自动投影到 21x21 边缘。
   - **并且评估 MoveDecision 时，留出 `u_trap_culdesac` 和 `indoor_rooms_doorways` 或未见随机种子测真泛化成功率！**
