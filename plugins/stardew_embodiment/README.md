# 星露谷数字人 v3.1（stardew_embodiment）

[![License](https://img.shields.io/badge/license-MIT-green.svg)](../../LICENSE)
[![WT v3.1](https://img.shields.io/badge/HuggingFace-WT%20v3.1-yellow)](https://huggingface.co/MiaoWuMiaoWuy/stardew-wt-v3.1-lora)
[![MD v3](https://img.shields.io/badge/HuggingFace-MD%20v3-yellow)](https://huggingface.co/MiaoWuMiaoWuy/stardew-md-v3)
[![Qwen3-1.7B](https://img.shields.io/badge/HuggingFace-Qwen3--1.7B-blue)](https://huggingface.co/Qwen/Qwen3-1.7B)

> 本项目采用 [MIT 许可证](../../LICENSE) 开源。模型权重见「[三个模型](#三个模型)」。

```
写这个插件的初衷，是让星露谷里的角色真的能自己过日子
不是每一步都问一次大模型，而是让她有自己的“眼睛”和“肌肉”
```

## 写在最前面

- 这里是 `Meowlisis` 的星露谷数字人插件源码（`plugins/stardew_embodiment/`）。
- 需要配合星露谷 **SMAPI 4.x + 游戏 1.6.15** 和本仓库的 `Meowlisis.StardewEmbodiment` Mod 使用。
- 所有地图 / 碰撞 / 岸点 / NPC 日程 / 动作执行都来自游戏内 Mod（REST `127.0.0.1:8766`），Python 侧不猜坐标。
- 单机时走路、接地都不调用云端 API；只有“今天做什么”和复杂界面会问主 LLM。
- 运行环境：Windows 10/11、Python 3.11（项目内置 `runtime`），依赖见 `requirements.txt`。
- 感谢这些项目：星露谷 [SMAPI](https://smapi.io)、语义接地基座 [Qwen3-1.7B](https://huggingface.co/Qwen/Qwen3-1.7B)、以及 [Meowlisis](../../README.md) 主项目。

## 功能说明

**单机：自己过日子**

- 农场：清草、开垦、播种、浇水、收获、出货、整理背包、照顾动物、建造、升级
- 矿洞：下矿、找梯子/竖井、敲矿石/巨石、开宝箱、电梯；遇怪自动迎战，深层自动提高吃药线
- 钓鱼：找岸、抛竿、提竿、完成小游戏；收蟹笼
- 城镇：商店买卖、送礼/生日、告示板、博物馆、社区中心收集包、铁匠/木匠、买动物
- 生活：做饭、看电视、节日、睡觉、技能职业选择、写日记/长期记忆
- 主动分享：升级、险胜、新朋友等时刻可按配置发 QQ / 语音

**联机：当农场工人**

- 有自己的小屋，也能串门、借宿、集合、跟随、向队友求婚
- 聊天分级：`solo` 不打断任务、`hybrid` 闲聊快回/协作指令重规划、`command` 收到即中断
- `ReadyCheckDialog` 静默等待，绝不关掉取消全员就绪；提前回家等队友

**战斗与保命**

- 矿洞里怪进 3 格（飞行怪 5 格）就提前停手迎战，不等掉血
- 飞行怪按速度预判 6 帧，深层/骷髅洞穴/火山自动提高吃药线
- P0 血线/体力/强睡时间三重保命；点停止会立即打断长任务

**调试面板**

- 主 LLM 每轮输入/输出、WT 接地、执行进度、token 成本都可见：`dashboard/`

## 程序逻辑

### 一、主 LLM 只做宏观计划

```
对应模块：
agent/control/ctl_planning.py
agent/schemas_v2.py
```

思路：主 LLM 不做“每一步怎么走”，只负责“今天做什么”。它看到状态简报，输出 1～5 条
`MacroPlanStep`；每条只写目标类型、目标提示、可选能力参数，不写地图坐标，也不直接选工具。

1. **计划契约**：`goal_type` 只有 `location_activity / entity_interaction / area_exploration /
   return_and_rest / capability` 五种；`target_hint.kind` 必须是真实世界索引里存在的类型。
2. **能力分支**：`capability` 直接走本地服务（合成、做饭、出货、战斗、联机 `mp_*` 等），不经过 WT。
3. **预算与失败**：默认 `agent.max_llm_calls_per_day=20`，界面额外 6 次；失败带真实原因回主 LLM，
   本地层不编造成功，也不会每 tick 重发请求。
4. **复杂界面**：对话/商店/取名/节日/升级一律交主 LLM 决策；预算耗尽时保留现场等待，不本地代选。

### 二、WT 语义接地：计划 → 真实坐标

```
对应模块：
agent/grounding/
checkpoints/.../wt_v31_sft_final（或下载 HF 的 WT v3.1）
```

思路：WT 是一个 1.7B 的本地小模型，输入一条计划和玩家状态，输出严格 JSON：
“去哪个地图、哪个坐标、执行哪个原语”。它只负责接地，不负责聊天和决策。

1. **四态输出**：`exact_local_entity / cross_map_known_entity /
   search_candidates_unknown_location / escalate_to_main_llm`。
2. **硬校验**：地图、坐标、实体、动作、工具、可达性逐项校验；不合格直接拒收，交回主 LLM。
3. **不编坐标**：主 LLM 可以写 `location_hint=unknown`，由 WT 在真实世界索引里找候选。
4. **联机边界**：客机在自己小屋时把当前地图临时当作 `FarmHouse`；在别人屋里拒绝走 WT，
   改走 `go_map` / `mp_visit_house`。模型权重不用为联机重训。

### 三、MD 运动：按真实地图走路

```
对应模块：
agent/motion/
agent/travel_md.py
```

思路：MD 是一个不到 1 MB 的 ONNX 模型，拿玩家周围 21×21 的真实通行网格，逐步决定往哪走；
跨图由执行器查真实出口/建筑门，MD 只负责每一段。

1. **观测**：21×21 网格 × 11 通道（可走、传送、门、水、障碍、授权破坏、实体、目标、路径、危险、边界）+ 8 个 flag。
2. **执行**：只给格子序列，由游戏原生逐格控制器推进，不做模组内部 A*。
3. **无模型**：直接拒绝走路，不悄悄退回全局寻路；宁可停下也不乱走。
4. **战斗微步**：目标 ≤6 格时用同一套逐格执行贴近怪物，超出 6 格不追。

### 四、执行器、联机与反射

```
对应模块：
agent/execution/
agent/tasks/
agent/social/
game_mod/
```

思路：所有动作都落到游戏真实接口；联机、保命、战斗反应属于代码层，不额外调用模型。

1. **执行器**：59 个 Mod 动作（`BeginUsingTool` / `checkAction` / `tryToPlaceItem` / `shipItem`…），
   跨图走真实出口，失败原样上报。
2. **长任务**：`MineTask / FarmTask / MachineTask / FacilityTask` 负责下矿、农活、机器和设施；
   矿洞内 tick 压到 80ms（受击 20ms），掉血/怪物逼近会提前中止当前动作。
3. **联机**：`mp_sync` 热同步农场与多小屋；`mp_director` 按 `solo/hybrid/command` 分级处理聊天；
   `mp_*` 能力处理集合、串门、借床、求婚。
4. **保命**：P0 血线/体力/时间本地撤退；`ReadyCheckDialog` 只等待不关菜单；晕倒/闷棍会把家和小屋算进安全点。

## 三个模型

| 模型 | 是做什么的 | 链接 |
|---|---|---|
| **WT v3.1** | 计划 → 地图 / 坐标 / 原语；Qwen3-1.7B + LoRA，本地推理 | [MiaoWuMiaoWuy/stardew-wt-v3.1-lora](https://huggingface.co/MiaoWuMiaoWuy/stardew-wt-v3.1-lora) |
| **MD v3** | 21×21 通行网格 → 下一步移动；ONNX，<1 MB | [MiaoWuMiaoWuy/stardew-md-v3](https://huggingface.co/MiaoWuMiaoWuy/stardew-md-v3) |
| **Qwen3-1.7B（WT 基座）** | WT 的底座模型，需从官方仓库下载后配合 LoRA 使用 | [Qwen/Qwen3-1.7B](https://huggingface.co/Qwen/Qwen3-1.7B) |

- WT 仓库里放了 `adapter_model.safetensors`、`adapter_config.json`、tokenizer 和 `wt31-lora.gguf`；
  基座不在仓库里，按 Qwen 官方仓库下载（Q8_0 即可）。
- MD 仓库里放了 `movedecision_2d.onnx`、`split.json`、`local_acceptance.json`。
- 主 LLM 不在这三个权重里：使用 DeepSeek API（OpenAI 兼容），地址见 `config.yml` 的 `llm`。

## 模型训练

WT 用 36,220 条合成接地意图做纯 SFT（LoRA `r=32/alpha=64`，从第一轮 SFT 的 `step_1500` 续训 2 epoch），
测试集 5,424 条：JSON 合法率 100%、`validate_output` 通过率 99.5%、`location_hint` 服从率 98.5%。

MD 用 7 类场景 × 400 episode 做 BC + DAgger，验收 21–50 格纯模型自主率 ≥85%、违规破障 0、误踩非目标 Warp 0。

完整数据管线、门禁表和复现命令见 [docs/TRAINING.md](docs/TRAINING.md)，
本机采集命令见 [train/README.md](train/README.md)。

## 快速开始

1. **装 Mod**：把 `game_mod/bin/StardewEmbodiment.dll` 和 `manifest.json` 放进
   `Mods/StardewEmbodiment/`；或从源码编译：

   ```powershell
   $dotnet = 'D:\.MYGames\StardewValley\X0015_v1.6.15.0\X0015\game\Stardew Valley\_dotnet6\dotnet.exe'
   & $dotnet build plugins\stardew_embodiment\game_mod\StardewEmbodiment.csproj -c Release `
     -p:GamePath='D:\.MYGames\StardewValley\X0015_v1.6.15.0\X0015\game\Stardew Valley' `
     -p:BaseIntermediateOutputPath="$env:TEMP\sdvbuild\obj\" -p:OutputPath="$env:TEMP\sdvbuild\bin\"
   ```

2. **下载模型**：WT 的 GGUF 基座 + `wt31-lora.gguf`，以及 MD ONNX，放到 `checkpoints/`，或任意路径后在配置里指向它。
3. **启动游戏并读档**，确认 `http://127.0.0.1:8766/ping` 有返回。
4. **WT 本地推理**：开始游玩时插件会自动检查 8089，并拉起 `tools/llama.cpp/llama-server.exe`
   （Qwen3 GGUF + LoRA，关闭 thinking）。也可以手动启动同一个命令：

   ```powershell
   plugins\stardew_embodiment\tools\llama.cpp\llama-server.exe `
     -m checkpoints\Qwen3-1.7B-GGUF\Qwen3-1.7B-Q8_0.gguf `
     --lora checkpoints\wt_v31_lora_cloud\model\wt31-lora.gguf `
     --host 127.0.0.1 --port 8089 -ngl 99 -c 4096 --parallel 1 `
     --reasoning-budget 0 --alias world-translator-v3
   ```

   需要换后端时，在 `model.wt_launch_command` 里写自定义启动命令；`model.wt_auto_start` 控制是否自动拉起。
5. **在 DSH 插件页启用**「星露谷数字人」，确认 `game.rest_url`、`model.wt_url`、`model.md_onnx_path`，
   按需打开 `auto_start`。
6. **可选面板**：`runtime\311\python.exe plugins\stardew_embodiment\dashboard\server.py`，
   浏览器打开 <http://127.0.0.1:8767/>。

## 配置

完整字段见 [`schema.py`](schema.py) 与 [`config.yml`](config.yml)。

| 分组 | 关键项 | 说明 |
|---|---|---|
| `game` | `rest_url` / `save_name` / `poll_interval` | Mod REST 地址与存档 |
| `model` | `wt_url` / `wt_model` / `md_onnx_path` / `md_mode` | WT 与 MD |
| `agent` | `max_llm_calls_per_day` / `ui_extra_llm_calls` / `p0_*` | 主 LLM 预算与保命线 |
| `multiplayer` | `enabled` / `default_mode` / `quick_chat_reply` / `p0_sleep_clock` | 联机社交层 |
| `share` | `enabled` / `qq_*` / `events` | 大事主动分享 |
| `debug` | `audit_log` / `audit_log_path` | WT/LLM 审计 |

## 目录结构

```
plugins/stardew_embodiment/
├── plugin.py                DSH 插件入口
├── schema.py / config.yml   配置面板与插件配置
├── agent/                   控制循环、WT 接地、MD 运动、执行器、任务、联机
├── game_mod/                SMAPI Mod 源码（59 个动作 + REST + 状态导出）
├── dashboard/               本地调试面板
├── scripts/                 回归测试与数据管线
├── train/                   WT / MD 训练与本机采集
├── docs/                    联机 / 训练 / 发布说明
├── checkpoints/             模型权重（不入库）
└── datasets/                真实世界与训练数据（不入库）
```

## To do list

1. 补齐姜岛/后期内容工具（核桃、鹦鹉、特别订单、齐先生、精通等）
2. 战斗补远程/炸弹/走位，减少深层矿洞风险
3. 把训练脚本快照与云端补丁合并回仓库
4. 补更多节日与联机的实机验证

## 相关文档

- 联机：[docs/MULTIPLAYER.md](docs/MULTIPLAYER.md)
- 训练与门禁：[docs/TRAINING.md](docs/TRAINING.md)、[train/README.md](train/README.md)
- 模型发布：[docs/HUGGINGFACE.md](docs/HUGGINGFACE.md)
- v3.1 调整：[docs/V3_V31_ADJUSTMENTS.md](docs/V3_V31_ADJUSTMENTS.md)
- 调试面板：[dashboard/README.md](dashboard/README.md)
- 开发者参考（开销与工具覆盖对比）：[docs/BENCHMARK.md](docs/BENCHMARK.md)

## 许可证

插件代码采用 [MIT 许可证](../../LICENSE)。模型权重按其仓库中的许可证使用：WT 跟随
[Qwen3-1.7B](https://huggingface.co/Qwen/Qwen3-1.7B)（Apache-2.0），MD 为 MIT。
