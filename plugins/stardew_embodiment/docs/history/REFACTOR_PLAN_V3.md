# 星露谷数字人 v3 · 重构方案与实施记录

> 目标：按 `插件工作逻辑.drawio.svg` 与用户确认的口径，把「每步问 LLM、LLM 选 52 个工具」改成
> **LLM 只出 WT 同构的宏步骤、WT 负责接地/感知/动作指导、本地负责执行与校验**；
> 同时补齐挖矿轮询、界面内容感知、LLM 自主种田、四层记忆/记事本、游戏刻时间调度。
>
> 约束：插件独立（不读写主项目记忆库）；主 LLM ≤20 次/游戏日、约 ¥0.05/日；
> 不传送；Mod 工具名/参数保持兼容；快速测试优先，不跑全游戏长测试。

## 1. 结构图读法（21 节点 / 26 边）

```
short_memory ─┐
记事本 ───────┼→ System_prompt ─┐
记忆摘要 ─────┘                  ├→ 输入 → 【决策】LLM
主链路/联机消息 → 插件决策是否需要干涉游戏操作 → User_prompt ─┘
                                 │
        ┌────────────────────────┴────────────────────────┐
        ▼ 行动类                                          ▼ ui交互类
  WorldTranslator → MoveDecision → 游戏客户端操作      ToolCalls → 游戏客户端操作
        │                                                  │
        └──────── 游戏对话框/任务/特殊事件/背包角色/游戏日总结 ─┘
                                 ▼
                          游戏反馈信息 → User_prompt
```

关键点：图里没有「LLM 从 52 个工具里选一个」；行动类由 WT 落地，界面类才走 ToolCalls。
因此主 LLM 的 JSON 必须与 WT QLoRA 训练输入同构，动作/原语选择交回 WT。

## 2. 契约（已落地）

### 2.1 主 LLM 宏计划（WT 同构）

```json
{
  "mode": "macro_plan|wait",
  "thought": "一句心里话",
  "mood": "2-4字",
  "plan_steps": [{
    "step_id": "s1",
    "intent_text": "去矿洞挖到 15 层",
    "goal_type": "location_activity|entity_interaction|area_exploration|return_and_rest",
    "target_hint": {"kind": "mine|npc|pet|crop|water_shore|shop|home|...", "name": null, "location_hint": "unknown"},
    "priority": 1,
    "stop_condition": "by 16:00",
    "params": {"mine": {"game_hours": 3, "target_floor": 15}}
  }],
  "todos": [{"op": "add", "text": "明天给潘妮送花", "priority": "high", "due_day": "Y1-Winter-11"}]
}
```

- `step.to_dict()` 只输出 WT 训练见过的 7 个字段，`params`/旧 `arrive_*` 不喂 WT。
- 主 LLM **不再输出** `arrive_primitive`、工具名、网格坐标。
- `params` 是运行时扩展：矿洞 session、农田 plot/seed/宽高、时间窗等。
- 每次调用目标 700–1000 输入 token；按 20 次/日约 ¥0.03–0.04。

### 2.2 WT v2（保留全部功能）

- 四态接地、感知摘要、动作指导全部保留。
- 运行时补齐 `in_mine` / `mine_level`；识别 `UndergroundMineN`（不再只认 `MineShaft`）。
- 矿洞内 `descend_mine` 走「已在地下」快路径；WT 不再误报「没有矿洞入口」。
- 模型不可用/输出不合法时，确定性接地回退现在会**先校验回退结果**，合法就继续执行，不无谓升级。
- 删除了「主 LLM `arrive_primitive` 无条件覆盖 WT」的 P1 规则。

## 3. 挖矿 MineTask（已落地 + 真机验证）

`agent/mine_task.py`：

- 目标：`target_floor` / `target_ores` / `game_hours`（LLM 指定，默认 3 游戏小时，上限 6）。
- 循环：读 `/world/location` 的梯子(173)/竖井(174)/出口(115)/石头/巨石 → MD 走到相邻格 →
  `interact`（梯子）或 `use_tool`（镐）→ 捡掉落；**不传送**。
- 进矿：MD 走到 `Action=Mine` 入口格旁，`interact`；不再调用 `explore_mine`
  （它会跑 900s 长循环并可能进战斗卡死）。
- 下梯：`interact` 梯子格；不再调用 `explore_mine`。
- 战斗：只对贴身的怪 `use_tool weapon` 挥一下；不调用 `fight` 长循环。
- 停止：目标层/矿数/到点/体力<20/23:00/背包满；结束时 `leave_mine`（自动选「离开矿井」）。
- session 结束或受阻才交 LLM 审查一次；循环内 0 次 LLM。
- 已真机验证：FarmHouse → Mine → 第 1 层 → 敲 3 块石头 → 下到第 2 层 → 离开回 Mine，全程无卡死。

## 4. 界面内容感知（已落地）

- Mod `StateApi.MenuInfo` 扩展：`menu_seq`、全类型 `text`、`options`、`option_details`、
  `elements`、`shop.items`、`naming`、`letter`、`choices`、`is_profession_chooser`。
- Python `_handle_ui`：
  - 无选项剧情：本地连续推进，多个页面合并；遇到选择题/关闭才停。
  - 有选项/商店/取名/职业/信件：完整内容给主 LLM，**一次**决策，最多 3 个动作。
  - `menu_seq` 去重 + 每次界面预算；失败兜底（选择题选 0 / 其它关闭），不再 6 秒空烧。
- 纯信件/出货结算：本地 `close_menu`，不调 LLM。

## 5. LLM 自主种田（已落地）

- `world_data.farm_plots()`：真实 `Diggable` 候选矩形（10×10 / 8×8 / 6×6 / 5×6 / 4×5），
  带 `plot_id`、障碍数、离农舍距离；田可以很大，不再默认小块。
- `world_data.crop_catalog()`：`Data__Crops` + `Data__Objects` 得到季节/成熟天数/再生/买价/卖价。
- `_state_brief` 提供 `farm` 计数、`farm.plots`、`seeds`（含 id/数量/季节/天数）。
- LLM 输出 `params.farm`：`plot_id`/`rect` + 宽高 + seed + ops（clear/till/plant/water/harvest/ship）。
- `agent/farm_task.py`：按矩形分批 `clear_area≤60` / `till_area≤80` / `plant_seeds≤200`；
  割草→开垦→播种同一矩形；哑成功检测（农场计数没变不算完成）。
- 不做固定每日种田脚本；LLM 决定种什么/多大/在哪，本地只执行。
- Mod 批量农活新增 `GoAdjacentAuto`（仅这 5 个批量工具允许原生 PathFindController 自动贴近），
  普通移动仍由 MD 驱动。

## 6. 四层记忆 + 记事本 + 时间（已落地）

存储：`plugins/stardew_embodiment/data/`（已加入插件 `.gitignore`）

| 层 | 文件 | 写入时机 | 是否召回 |
|---|---|---|---|
| 短期 | `days/<day>.jsonl` | 每个动作/事件 | 进当天 prompt |
| 日记 | `diary.jsonl` + `diaries.json` | 睡前 1 次 | **不召回**，只在 `recall` 时读 |
| 记忆摘要 | `memory.json.summaries` | 睡前 1 次，只收 NPC/存档发展/风险/里程碑，≤3 条 | 本地检索后召回 |
| 记事本 | `notebook.json` | LLM 认为“以后要做但现在不急”时 | 每次 prompt 的 pending |

- 睡前一次 LLM：日记 + 重要摘要 + 可选 todos；失败用模板，不重试。
- 短期流水：动作结果、P0、任务结束；`DayEnding` 或 24:00 触发睡前总结。
- 时间：所有 prompt 用 `game_clock:"07:40"`、`minutes_left_today`，并明确
  「游戏内 10 分钟≈现实 7 秒；6:00–24:00≈现实 12–13 分钟」；现实秒只用于动作超时。
- 调度：时间窗已过就跳过；连续两次错过则 120s 不再追问；只有睡觉/宵禁硬截止。
- 矿洞 session 由 LLM 指定游戏小时（默认 3，最大 6），不是现实 10 分钟。

## 7. 成本

| 项 | 数值 |
|---|---|
| 单次主 LLM | 700–1000 输入 + 150–250 输出 ≈ ¥0.0015–0.002 |
| 每天 20 次 | ≈ ¥0.03–0.04 |
| 睡前 1 次 | ≈ ¥0.002–0.003 |
| 目标 | ≤20 次/日、≤¥0.05/日 |

去掉 52 工具枚举、`arrive_primitive`、无谓 UI 重试是主要降本点。

## 8. 快速测试

```bash
runtime\311\python.exe plugins\stardew_embodiment\scripts\test_refactor_fast.py
```

覆盖：契约/WT 同构、游戏刻、四层记忆、农场地块/目录、MineTask（interact 下梯、不调 explore_mine）、
FarmTask 5×6 矩形、界面内容→choice。

真机冒烟（1–3 分钟）：
```bash
runtime\311\python.exe plugins\stardew_embodiment\scripts\play_game.py --instruction "去矿洞挖矿" --minutes 2
```

## 9. 文件改动

- `agent/schemas_v2.py`：宏步骤/解析去 `arrive_primitive`，`params` 运行时字段，`to_dict` 只出 WT 字段。
- `agent/agent_controller.py`：新 prompt、`in_mine/mine_level`、MineTask/FarmTask、`_decide_ui`、四层记忆、时间窗。
- `agent/mine_task.py`（新）：轮询挖矿。
- `agent/farm_task.py`（新）：矩形农活执行。
- `agent/memory_manager.py`：四层存储 + 睡前一次调用 + 原子写。
- `agent/game_clock.py`（新）：游戏刻/现实时间换算与可行性。
- `agent/world_data.py`：`UndergroundMineN`、`crop_catalog`、`farm_plots`。
- `agent/executor_v2.py`：`explore_mine` 防长循环、`ship_items`、`plant_seeds`、`use_tool` 坐标、哑成功、矿洞入口。
- `game_mod/StateApi.cs`：菜单结构化导出 + `menu_seq`。
- `game_mod/GameActions.cs`：批量农活 `GoAdjacentAuto`。
- `dashboard/server.py`：传入记忆、UI/task 事件。
- `scripts/test_refactor_fast.py`（新）。

## 10. 仍待继续

- 商店/取名/职业/信件的真机冒烟（当前结构已导出，离线有测试）。
- 矿洞战斗更稳的策略（当前只打贴身怪；远程怪/怪堆交给 P0/LLM 决策）。
- 农场浇水/收获的每日由 LLM 决策，未做自动日循环（按用户要求）。
- 长期记忆检索（BM25/2-gram）目前是轻量摘要列表；后续可加本地倒排。
- 面板对 `task`/`ui` 事件的完整可视化。
