# 星露谷数字人（stardew_embodiment）

面向 `YGZxingnaoP/.Meowlisis` 的星露谷数字人插件。游戏数据、碰撞、动作执行全部来自
游戏内 `Meowlisis.StardewEmbodiment` Mod（REST `127.0.0.1:8766`），Python 侧不猜地图。

详细方案与环境实测见：
[PLAN_星露谷数字人_真实对接_2026-12-05.md](../../工作流程解析/docs/PLAN_星露谷数字人_真实对接_2026-12-05.md)。

## 结构

```
plugins/stardew_embodiment/
├── plugin.py / schema.py / config.yml
├── agent/           REST 事件桥、控制器、真实地图、MoveDecision、WorldTranslator、记忆
├── game_mod/        新 Mod 完整源码（52 个动作 + 只读导出 + /step）
├── tools/           真实地图/矿洞导出、WT 数据集构建
├── train/           真实地图 21×21 环境、MoveDecision BC+DAgger、WT QLoRA
└── datasets/        real_world/（地图/矿洞/WT 数据）
```

## 对齐边界

- 执行层：`POST /command {"tool": "...", "args": {...}}`，与游戏内 52 个动作同一条路径。
- 状态：`GET /state` 提供真实时间/体力/位置/NPC/菜单；`GET /world/location?name=Farm`
  提供逐格图层、tile 属性、碰撞、物体、地形、建筑、NPC、动物。
- 单步：`POST /step {"dir": 0..3}` 只走一格，供 MoveDecision；不暴露给主 LLM。
- 未连接时 `prompt_hint()` 只说明“未连接”，不输出任何假进度。
- 开机自动读档已删除；用户明确开始玩且配置 `save_name` 时才 `/load`。

## 快速验证

```powershell
cd D:\.Meowlisis
runtime\311\python.exe scripts\test_stardew_plugin_e2e.py
```

```powershell
# 游戏已启动并进入存档后
runtime\311\python.exe plugins\stardew_embodiment\tools\export_real_world.py --only-locations --force
runtime\311\python.exe plugins\stardew_embodiment\tools\export_mines.py --start 1 --end 120
runtime\311\python.exe plugins\stardew_embodiment\tools\build_worldtranslator_dataset.py --per-map 250
```

## 训练

```powershell
cd plugins\stardew_embodiment\train
..\..\..\runtime\311\python.exe collect_movedecision_data.py --episodes-per-scenario 200
..\..\..\runtime\311\python.exe train_movedecision.py --episodes-per-scenario 200 --epochs 12 --dagger-rounds 2
..\..\..\runtime\311\python.exe train_worldtranslator_sft.py --base-model Qwen/Qwen3-4B-Instruct-2507
```

WorldTranslator 验收必须提供模型真实输出：

```powershell
..\..\..\runtime\311\python.exe train_worldtranslator_sft.py --eval-only `
  --data ..\datasets\real_world\wt\test_holdout_mine.jsonl `
  --predictions <模型输出.jsonl>
```

四项门禁：JSON 解析 ≥ 99.5%、幻觉 = 0%、召回 ≥ 95%、`target_accessibility` 恒为 `unknown`。
