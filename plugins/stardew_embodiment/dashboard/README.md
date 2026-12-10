# 星露谷数字人 · 本地调试面板（dashboard）

真实运行 `stardew_embodiment` 插件，并把**每一轮决策**可视化：主 LLM 的 system / user prompt、
原始输出、解析后的 JSON、WT v3.1 的输入输出、执行器逐条进度、token 与成本。

- 只读复用 `agent/` 下的现有逻辑，**没有修改** `agent/`、`game_mod/`、`train/` 里的任何文件；
- 本目录只有三个文件：`server.py`、`index.html`、`README.md`；
- 服务只依赖标准库（`http.server`），不引入 fastapi / uvicorn；
- 面板不造假：每个事件都来自真实调用，没有事件就保持空状态。

## 一、启动（两条命令）

前置：游戏已启动、SMAPI 模组 `Meowlisis.StardewEmbodiment` 在跑（REST `127.0.0.1:8766`），
Python 用工作区自带的 `runtime\311\python.exe`（不是系统 python）。

```powershell
cd D:\.Meowlisis

# 1) WT v3.1 本地推理服务（OpenAI 兼容，端口 8089）
runtime\311\python.exe plugins\stardew_embodiment\tools\wt_server.py `
    --base plugins\stardew_embodiment\checkpoints\Qwen3-1.7B-GGUF `
    --gguf plugins\stardew_embodiment\checkpoints\Qwen3-1.7B-GGUF\Qwen3-1.7B-Q8_0.gguf `
    --gguf-lora plugins\stardew_embodiment\checkpoints\wt_v31_lora_cloud\model\wt31-lora.gguf `
    --port 8089

# 2) 调试面板（端口 8767，只绑 127.0.0.1）
runtime\311\python.exe plugins\stardew_embodiment\dashboard\server.py
```

然后浏览器打开 **<http://127.0.0.1:8767/>**。

面板启动时会自动装配 controller（world 索引 / WT 客户端 / 执行器 / MoveDecision v3 ONNX /
主 LLM），装配完成后顶部徽标显示「已就绪」。点「开始」时：

1. 先真实探测游戏 `/ping`（标题界面也返回 ok），调不通就**直接拒绝**并写一条 `error` 事件（不会假装开始）；
2. 当前存档和 `--save` 指定的存档不一致时调用 `/load` 加载它，并等 `/state.ready=true`
   （`--save` 默认取 `config.yml` 的 `game.save_name`；留空则沿用游戏当前存档）；
3. `controller.start_playing()` → 把指令 `push_user_suggestion()` → 按设定分钟数运行，到点自动停。

可选参数：`--port 8767`、`--host 127.0.0.1`、`--save <存档名>`、
`--wt-url http://127.0.0.1:8089/v1/chat/completions`。

## 二、端口与进程

| 端口 | 用途 | 谁提供 |
| --- | --- | --- |
| 8766 | 游戏 REST（`GET /state`、`POST /command`） | SMAPI 模组 |
| 8089 | WT v2 推理（OpenAI 兼容） | `tools/wt_server.py` |
| 8767 | 本调试面板 | `dashboard/server.py` |

## 三、界面说明

**顶部**

- 「开始 / 停止」：开始需要先装配完成；运行中会显示剩余时间，到时长自动停止。
- 指令框：例如 `去农场水边钓鱼 3 次`，回车即可开始；分钟数控制本次运行时长。
- 状态徽标：游戏连接（含存档名）、WT 连接（推理中会显示「WT 推理中…」）、运行中、装配状态。
- 累计 token / 累计成本：来自主 LLM 返回的**真实 usage**（`deepseek-flash`：输入 ¥1.15/百万、
  输出 ¥3.4/百万），鼠标悬停可看 in/out 明细；游戏内时间、位置来自 `/state`。

**左栏 · 对话流**

每次「主 LLM 调用 + 后续执行」聚合为一轮卡片（最新在最上面，选中某轮后右栏联动）：

- 轮次号、时间、状态（进行中 / 完成 / 需升级 / 失败）、mode、心情、LLM 耗时、token；计划来源
  （主 LLM / 本地兜底 / P0 保命打断）；
- 主 LLM 的 `thought`；
- 计划步骤列表：每步的 WT 摘要（`last_mode · 目的地 · 原语 · 是否校验通过`）和执行结果
  （`steps`、`travel_legs`、耗时、升级原因）。

**右栏 · 当前轮次详情**（选中的那一轮）

- 本轮概要：状态、计划来源、触发原因、模型、LLM 耗时、真实 usage、成本、thought/mood/活动；
- System Prompt 全文（可复制）；
- User Prompt：JSON 美化、可折叠、可复制；
- LLM 原始输出：原始字符串 + 严格解析是否通过 + 解析错误清单；
- 解析后的 JSON（`MacroPlanResponse`）；
- 每一步一组：WT 输入（>20KB 自动截断并标注）、WT 输出（`last_mode` / `valid` / `errors` /
  耗时 / `WTOutputV2` JSON）、执行轨迹（`on_progress` 逐条进度 + `ExecResult` 字段）；
- 界面决策（对话/菜单时的 `ui_text` / `ui_options` / `complex_action`）；
- Token / 成本：真实 usage 与 `controller.ledger` 两种口径对照；
- 角色记忆 / 主动分享。

**底部 · 实时日志**

所有事件按时间追加（最近 500 条），默认自动滚动；不同 kind 有不同颜色。自动滚动可取消。

所有 JSON 块都可折叠、带「复制」按钮。

## 四、HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/start` | body `{"instruction": "...", "minutes": N}`，开始自动游玩 |
| POST | `/api/stop` | 停止（协作式，见限制） |
| GET | `/api/state` | 快照：装配状态、游戏/WT 连接、session、controller 快照、ledger、usage、game_state（位置/时间/体力/背包/菜单） |
| GET | `/api/events?since=<seq>` | 增量事件；支持 `&wait=<秒>` 长轮询 |
| GET | `/api/stream?since=<seq>` | SSE 实时推送 |
| GET | `/api/health` | 面板自身存活 |

事件统一为 `{seq, ts, kind, payload}`，`seq` 单调递增。

## 五、事件字典与采集方式

| kind | 内容 | 采集方式（只包装实例方法，不改源码） |
| --- | --- | --- |
| `llm_request` | 发给主 LLM 的 messages 原文（system+user 全文）、模型、reason、字符/2 估算 token | 包装 `llm_chat_fn` |
| `llm_response` | 原始字符串、严格解析后的 `MacroPlanResponse` dict、解析错误、**真实 usage**、耗时 | 同上（直接拿 OpenAI SDK 的 `resp.usage`） |
| `plan` | 本轮计划步骤（step_id / intent_text / goal_type / target_hint / priority）、queue、来源、epoch | 包装 `_apply_macro`；另接 `_p0_interrupt` |
| `wt_input` | 该步喂给 WT 的完整输入 dict（>20KB 截断并标注原始字节数） | 包装 `WT.build_input` |
| `wt_output` | `WTOutputV2` dict、`last_mode`（model/fallback_*）、`valid`、`errors`、耗时 | 包装 `WT.ground_step` |
| `exec` | `phase=start/progress/result`；result 含 `ok/message/steps/travel_legs/searched/needs_escalation/escalation_reason/elapsed` | 包装 `executor.execute` 的 `on_progress` |
| `ui` | 对话/菜单时的 `ui_text` / `ui_options` / `is_question` / 主 LLM 给出的 `complex_action` | 包装 `_request_macro_plan`（reason=complex_ui:*）+ `_state_brief` |
| `ledger` | 每次主 LLM 调用后的 `controller.ledger` 累计 + 真实 usage 累计 + 估算成本（两种口径） | 调用返回后（controller 记完账）读取 `ctl.ledger.summary()` |
| `memory` | `live_context` 的 thought / mood / activity / goal / 位置时间；`on_proactive_share` 的角色反馈 | 包装 `tick` + 设 `on_proactive_share` 回调 |
| `error` | 异常（主 LLM / WT / 执行器 / tick / 装配 / 会话） | 各包装层 try/except |
| `status` | 装配、开始、停止等生命周期消息 | 面板自身 |

说明：

- `llm_request` 里的 token 是字符数/2 的估算（与 controller 口径一致）；`llm_response.usage`
  是 API 返回的真实值，成本按真实值算。
- `controller.ledger` 的 token 也是字符数/2 估算，所以右栏「Token / 成本」同时给出两套数字，不混用。
- `exec` 的 progress 事件顺序就是执行器真实调用顺序（含 MD v3 的寻路/破障消息）。

## 六、实测记录（2026-12-06，存档 `Test_453649310`）

指令 `去农场水边钓鱼 3 次`，1.2–1.5 分钟，真实游戏 + 真实 DeepSeek + 真实 WT：

| 指标 | 结果 |
| --- | --- |
| 事件总数 | 70（`llm_request` 4 / `llm_response` 4 / `plan` 4 / `ledger` 4 / `wt_input` 5 / `wt_output` 5 / `exec` 28 / `memory` 7 / `status` 9） |
| 累计真实 token | 4910（3075 in / 1835 out），成本 ¥0.009775 |
| 真实 gameplay | 从 (58,33) 一路破障走到岸边 (39,48)，成功抛竿钓到 1 次（背包满只拿到垃圾），随后转向箱子 |
| WT | 一次 r3 adapter 推理：`last_mode=model`、`valid=true`、40.9s；GGUF 基座（无 adapter）时：`fallback_parse_error`、4–14s |

> 观察到的真实问题（面板只如实展示，不属面板 bug）：
> 1. 该存档背包 12 格全满，主 LLM 反复规划「存东西/整理背包」，WT 多次回退；
> 2. 用 `checkpoints/Qwen3-1.7B-GGUF` 基座（没挂 `wt_v2_lora_r3`）时 WT 输出频繁 JSON 解析失败，
>    面板显示 `last_mode=fallback_parse_error`、`valid=false`——要得到模型接地请按第一节用 r3 adapter。

另外跑过一次 1 分钟、84 条事件的会话（WT 服务在测试过程中被停掉）：7 轮主 LLM、9 次 WT 全部
`last_mode=fallback_model_unreachable`、执行器每次都升级，面板顶部 WT 徽标同步变红、`wt_output`
里带真实错误 `<urlopen error [WinError 10061] ...>`。累计 9586 token / ¥0.020325。这验证了
「WT 挂了面板不会编造接地结果」，也说明跑之前要先确认 8089 在监听。

## 七、已知限制

- **停止是协作式的**：`/api/stop` 只把 `controller.playing=False` 并 `stop_thread()`（join 5s），
  正在执行的 tick（一次 WT + 寻路 + 原语）可能继续跑完，所以停止后仍可能看到 `exec` / `plan` /
  `memory` 事件落地（实测停止后还有 8 条）。这是 controller 现有行为，面板没有强行杀线程。
- **WT 慢会限制轮次**：`wt_server.py` 的 transformers 后端一次接地约 15–45s，90 秒只能跑 2–4 轮；
  想要更密的面板采样，换 llama.cpp / GGUF 后端（注意挂 LoRA，否则会 `fallback_parse_error`）。
- **WT 探活**：推理期间 `/health` 可能被拖慢，面板在 `wt_inflight > 0` 时跳过探活并显示
  「WT 推理中…」，避免把「正在思考」误报成断连；但此时状态沿用上一次探测结果。
- **事件只在内存**：重启 server 即清空，最多保留 6000 条；浏览器侧保留最近 6000 条事件、500 条日志。
- **WT 输入截断**：面板展示限制 20KB，超长只截断展示（送给 WT 的输入本身不截断）。
- **依赖私有方法包装**：`_apply_macro` / `_p0_interrupt` / `_request_macro_plan` / `_state_brief`
  属于 controller 内部方法，若 `agent/` 重构需同步调整 `server.py`（这是「不改 agent」的代价）。
- **会自动读档**：当前游戏内存档不是 `Test_453649310` 时会 `POST /load` 切过去（会重载该存档）。
- **无鉴权**：仅监听 `127.0.0.1`，给本机调试用，不要暴露到公网。
- **SSE 兼容**：若浏览器/代理不支持 SSE，可用 `http://127.0.0.1:8767/?nosse=1` 走 2 秒轮询。

## 八、只读声明

本目录实现全部通过包装实例方法采集数据，`agent/`、`game_mod/`、`train/` 下的文件一行未改；
面板崩溃、WT 挂掉或游戏断开都只会在事件流里留下 `error`，不会影响插件自身运行。
