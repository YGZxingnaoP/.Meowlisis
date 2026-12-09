# 星露谷数字人 v2 · 架构与实现逻辑

> **2026-12-07 重构（v3）**：主 LLM 不再输出 `arrive_primitive`/工具名，宏步骤与 WT QLoRA
> 训练输入同构；矿洞改 `MineTask` 轮询（interact 下梯、use_tool 敲石，不走 explore_mine 长循环）；
> 界面内容结构化导出、无选项剧情批量合并；种田由 LLM 选地块/作物/大小、本地矩形执行；
> 四层记忆/记事本/游戏刻调度已接线。详细方案见 [REFACTOR_PLAN_V3.md](REFACTOR_PLAN_V3.md)。

> 本文解释「插件到底怎么运转」。方案原文见 [implementation_plan.md](implementation_plan.md)，
> 云端训练步骤见 [../TRAINING_RUNBOOK.md](../TRAINING_RUNBOOK.md)，实时状态见 [STATUS.html](STATUS.html)。

## 1. 五层结构（谁负责什么）

```
Meowlisis 主链路（对话 / 记忆 / 人设）
  │ prompt_hint() / qq_knowledge() 只读内存快照
  ▼
Layer 1 · 主 LLM（ctx.llm()，严格 JSON：MacroPlanResponse）
  │ 只出 2–5 条 MacroPlanStep：intent_text + goal_type + target_hint(kind/name/location_hint=unknown)
  │ 不输出 arrive_primitive/工具名/坐标；复杂界面才单独走 UI 决策 JSON；params 可带 mine/farm/时间窗
  │ 绝不输出坐标；复杂界面（对话/商店/取名/节日）也在这里决策
  ▼
Layer 2 · WorldTranslator v2（agent/world_translator_v2.py）
  │ 输入：1 条 MacroPlanStep + 真实世界紧凑索引（地图/岸边/NPC日程/跨图图/作物/营业时间）
  │ 输出：WTOutputV2 四态接地
  │   1 exact_local_entity          当前图直接命中
  │   2 cross_map_known_entity      实时索引知道在另一张图
  │   3 search_candidates_unknown_location  去向不明 → 有序候选巡检表
  │   4 escalate_to_main_llm        缺前提 / 复杂界面 / 全落空
  │ 有本地模型（llama-server + json_schema/GBNF）就用模型；没有就用确定性接地（同一套真值口径）
  ▼
Layer 3 · 执行器（agent/executor_v2.py + agent/move_decision_v3.py）
  │ 跨图：travel_to / festival enter / world graph 选路
  │ 追踪：/track_npc（NPC）或实时坐标 interact（宠物/动物）
  │ 巡检：按 search_candidates 逐图找，命中即切换追踪
  │ 单图移动：MD v3 11 通道 ONNX 逐格 → 撞墙熔断 → Mod A* 兜底
  ▼
Layer 4 · 动作原语（52 个 Mod 工具）
  │ fish / harvest_crops / water_crops / interact / use_tool / ship_items / sleep / explore_mine …
  │ 复杂界面一律挂起上报（绝不乱点对话/商店/取名）
  ▼
Layer 5 · SMAPI Mod（game_mod/，REST 127.0.0.1:8766）
     /state /command /step /events
     /world/locations /world/location /world/asset /world/mine /world/warp
     /world/fishing_spots /world/npcs_and_pets /world/special_maps /world/world_graph
     /world/game_data /world/game_data_caps   ← 全量游戏数据（等于解 XNB）
     /world/time                              ← 采样专用拨时钟
```

## 2. 一次决策的完整生命周期

1. `plugin.py` 启动后台线程（`StardewAgentController._loop`），每 `poll_interval` 秒 tick 一次。
2. tick 读 `/state` → 刷新 `LiveContextSnapshot`（时间/体力/位置/背包/菜单），每 20s 拉一次
   `/world/npcs_and_pets` 更新实时世界索引。
3. P0 判定（血量<25% / 体力≤8 / ≥25:00）→ 边沿触发一次硬打断，直接排「回家睡觉」救援计划（不走主 LLM）。
4. 界面态（Dialogue/ShopMenu/NamingMenu/…）→ 交给主 LLM 的 `complex_ui_action`，按界面签名去重，5s 内不重复点。
5. 计划队列空 → 请求主 LLM 产出 `MacroPlanResponse`（严格解析，失败写审计并回退规则计划）。
6. 取一条 step → `WorldTranslatorV2Service.ground_step()` → 四态 + 原语 → `StardewExecutorV2.execute()`。
7. 执行结果：
   - 完成 → 标记 step completed，取下一条；
   - 需要主 LLM（对话/商店/节日/缺工具/背包满/找不到）→ 带上原因重新规划；
   - 无主 LLM 时清空当前步并冷却，绝不死循环。
8. `plan_epoch` 乐观锁：执行前后 epoch 变了（被 P0/P1 打断）就丢弃旧结果。

## 3. 关键数据从哪来（零编造）

| 用途 | 来源 | 文件 |
|---|---|---|
| 地图/碰撞/物体/建筑/门 | 存档内真实 GameLocation 导出 | `datasets/real_world/maps/*.json`（87） |
| 全部真实地图布局+Warp/Action | 游戏 Content 的 `Maps/*`（等于解 XNB） | `datasets/real_world/all_maps/*.json`（259） |
| 矿洞 150 层 | `/world/mine` 逐层进图导出 | `datasets/real_world/mines/*.json` |
| 真实可抛竿岸边 | 复用游戏 `BestCast/Fishable` 判定 | `fishing_spots.json`（394 格 / 20 图） |
| NPC/宠物实时归属+日程 | `Utility.getAllCharacters` + `NPC.Schedule` | `npcs_and_pets.json` + 6 个时段快照 |
| 跨图连通图 | 真实 warp + 建筑门 + LockedDoorWarp（含营业时间） | `world_graph.json`（283 边） |
| 节日真实状态 | `Game1.isFestival` + 真进节日抓 Temp 地图 | `festival_snapshot.json` |
| 全量游戏数据表 | 游戏自己的 Content 加载器 | `game_data/*.json`（123 表） |

## 4. 两个模型

- **WorldTranslator v2**（Qwen3-1.7B QLoRA，~1.5GB 显存）：把一条小计划接地成
  目的地/候选巡检/原语。训练数据 `datasets/wt_v2_sft/`，6 大样本族、147 个场景、24,000 条，
  train 严格不含 Forest/Woods/Backwoods 与 Mine/Beach/Caldera 家族。

  本地文件位置（本机实测用）：
  - 基座：`checkpoints/Qwen3-1.7B`（3.80 GB，两个 shard + tokenizer 齐全）
  - adapter：`checkpoints/wt_v2_lora_r3`（当前在用）、`checkpoints/wt_v2_lora_r2`（上一代，可做对照）；更早的 r1 / ckpt600 / 中途检查点都收在 `checkpoints/old_version/`
  - 本机验测：`scripts/test_wt_local.py`（默认就用上面的基座）+ `scripts/wt_local_report.py`（四项指标）
- **MoveDecision v3**（11 通道 21×21 + 8 flags，95K 参数 → <1MB ONNX）：
  自我中心局部运动，含前瞻路标、目标连接点、禁踩 Warp、足迹热图；BC + DAgger + 三层反直线稀释。
  训练数据 `datasets/movedecision_v3/`，7 场景、2,796 局、64,740 步。

## 5. 未接线/保留但暂不用

- `agent/game_bridge.py`（旧 WS 8769 桥）、`agent/map_manager.py`（旧 8 通道玩具地图）、
  `agent/world_translator_service.py`（v1 筛选器）、`agent/world_graph.py`（硬编码 warp 表）：
  **运行时不引用**，但 `scripts/stardew_move_suite.py` 等旧脚本还在用，按「可能有用不删」保留。
- `docs/history/smapi_ref/`：旧 WebSocket 事件推送与 v2 导出参考实现；`WorldExportV2.cs` 已合入 `game_mod/`，
  参考版保留做对照。
- `datasets/movedecision_2d/`、`datasets/movedecision_real/`、`datasets/worldtranslator_sft/`：v1/v2 旧数据集，保留对照。
- `stardew_embodiment_plugin.zip`：早期导出快照，保留备份。

## 6. 文件地图

```
plugins/stardew_embodiment/
├── plugin.py                ToolboxPlugin 入口（prompt_hint / qq_knowledge / 控制工具）
├── schema.py / config.yml   GUI 配置面板与独立配置
├── requirements.txt         运行期 + 云端训练依赖
├── TRAINING_RUNBOOK.md      云端训练/门禁/回传步骤
├── agent/                   运行时（rest_client / world_data / grid_world / world_translator_v2 /
│                            executor_v2 / move_decision_v3 / agent_controller / schemas_v2 / memory）
├── game_mod/                SMAPI Mod 源码（52 原语 + REST + 全量导出）
├── tools/                   export_real_world / export_mines / export_world_v2 /
│                            crawl_game_data / build_wt_v2_dataset
├── train/                   real_env_2d_v3 / collect_movedecision_v3 / train_movedecision_v3 /
│                            train_wt_v2_lora / eval_wt_v2_gates / eval_e2e_semantic_chain
├── datasets/real_world/     maps / all_maps / mines / fishing_spots / npcs_and_pets /
│                            world_graph / special_maps / festival_snapshot / npc_snapshots / game_data
├── datasets/wt_v2_sft/      train/val/test.jsonl + manifest.json
├── datasets/movedecision_v3/*.npz + manifest.json
└── docs/                    implementation_plan.md / STATUS.html / 历史文档
```
