# 星露谷数字人 v2（stardew_embodiment）

面向 `YGZxingnaoP/.Meowlisis` 的星露谷数字人插件。**所有地图 / 碰撞 / 岸点 / NPC 日程 / 动作执行都来自游戏内
`Meowlisis.StardewEmbodiment` Mod（REST `127.0.0.1:8766`）**，Python 侧不猜坐标。

v2 架构（见 `implementation_plan.md`）：

```
主 LLM（Meowlisis ctx.llm()）→ MacroPlanStep（允许 location_hint=unknown，不编坐标）
      ↓
WorldTranslator v2（Qwen3-1.7B 本地 / 无模型时确定性四态接地）
  exact_local_entity / cross_map_known_entity / search_candidates_unknown_location / escalate_to_main_llm
      ↓
执行器（52 个真实 Mod 原语 + 跨图 travel_to + track_npc + 硬前提升级）
      ↓
MoveDecision v3（11 通道 + 8 flags，BC+DAgger ONNX；未训练时用真实地图 A*）
```

文档入口：

- **实现逻辑**：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)（五层结构 + 一次决策的完整生命周期 + 数据来源）
- **实时状态面板**：[docs/STATUS.html](docs/STATUS.html)（直接用浏览器打开）
- **云端训练**：[TRAINING_RUNBOOK.md](TRAINING_RUNBOOK.md)
- **方案原文**：[docs/implementation_plan.md](docs/implementation_plan.md)
- **历史文档**：`docs/history/`（旧 WebSocket 对接指南、v2 重构草稿、4090 旧笔记、外部 AI 方案）

## 结构

```
plugins/stardew_embodiment/
├── plugin.py                 ToolboxPlugin 入口（prompt_hint / qq_knowledge / control 工具）
├── schema.py / config.yml    GUI 配置面板与插件独立配置
├── agent/
│   ├── rest_client.py        真实 REST 8766 客户端（唯一执行/读取入口）
│   ├── world_data.py         真实世界索引（地图/岸边/NPC日程/跨图图/作物/采集物/营业时间）
│   ├── grid_world.py         真实网格：碰撞/破坏代价/真实连接点 + 11 通道
│   ├── world_translator_v2.py WT v2 四态接地（含训练标签生成器 resolve_reference）
│   ├── mine_task.py          轮询挖矿（interact 下梯 / use_tool 敲石 / leave_mine）
│   ├── farm_task.py          LLM 选定矩形后的清草/开垦/播种执行
│   ├── executor_v2.py        四态执行器（跨图/追踪/巡检/原语/升级）
│   ├── agent_controller.py   主循环：宏计划 / 长任务 / 界面决策 / 四层记忆
│   ├── schemas_v2.py         严格契约（MacroPlanStep / MacroPlanResponse / WTOutputV2）
│   └── …（memory_manager / schemas / game_clock / grid_world）
├── game_mod/                 SMAPI Mod 源码（52 原语 + REST + v2 只读导出）
├── tools/
│   ├── export_real_world.py  导出 87 地点 + assets
│   ├── export_mines.py       导出 150 层真实矿洞
│   ├── export_world_v2.py    导出岸边/NPC与宠物/特殊地图/跨图图（v2）
│   └── build_wt_v2_dataset.py 构建 WT v2 训练集（6 族 · 140+ 场景 · 双留出）
├── train/
│   ├── md/common/real_env_2d_v3.py   MD v3 真实地图 11 通道环境
│   ├── md/local/collect_movedecision_v3.py  采集 MD v3 轨迹
│   ├── md/cloud/train_movedecision_v3.py    BC+DAgger+三层反稀释+ONNX
│   ├── wt/cloud/train_wt_v2_lora.py         WT v2 QLoRA（云端）
│   ├── wt/common/eval_wt_v2_gates.py        门禁
│   └── legacy/                               v1/v2 旧脚本
└── datasets/
    ├── real_world/  maps/ mines/ fishing_spots.json npcs_and_pets.json world_graph.json
    └── wt_v2_sft/   train/val/test.jsonl + manifest.json
```

## 对接边界

- 执行层：`POST /command {"tool","args"}`（52 原语）、`POST /step`、`GET /state`。
- 世界：`GET /world/locations`、`/world/location`、`/world/fishing_spots`、`/world/npcs_and_pets`、
  `/world/special_maps`、`/world/world_graph`、`/world/mine`。
- 未连接时 `prompt_hint()` 只说“未连接”，不输出假进度。
- 复杂界面（对话/商店/取名/节日/升级）一律升级主 LLM，本地层绝不擅自乱点。

## 采样（游戏运行且已读档时）

```powershell
cd D:\.Meowlisis
runtime\311\python.exe plugins\stardew_embodiment\tools\export_real_world.py --only-locations --force
runtime\311\python.exe plugins\stardew_embodiment\tools\export_mines.py --start 1 --end 150
runtime\311\python.exe plugins\stardew_embodiment\tools\export_world_v2.py
runtime\311\python.exe plugins\stardew_embodiment\tools\build_wt_v2_dataset.py --total 24000
```

## 训练（云端 GPU，禁止本地训练）

见 [TRAINING_RUNBOOK.md](TRAINING_RUNBOOK.md)。两个模型：

1. **WorldTranslator v2**：Qwen3-1.7B + QLoRA，数据 `datasets/wt_v2_sft/`；
2. **MoveDecision v3**：11 通道 CNN，数据 `datasets/movedecision_v3/`，导出 `<1MB` ONNX。

门禁（必须用模型真实输出）：

- JSON 可解析率 = 100%（约束解码）
- 实体/坐标幻觉 = 0
- 目的地命中率 ≥ 92%
- 四态分类准确率 ≥ 94%
- `target_accessibility == "unknown"` = 100%
- MD v3：21–50 格纯模型自主率 ≥ 85%、违规破障 = 0、误踩非目标 Warp = 0
