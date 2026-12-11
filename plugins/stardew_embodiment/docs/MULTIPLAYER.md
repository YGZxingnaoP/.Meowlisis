# 联机（多人）适配说明

本文件对应 2026-12 的联机改造：把所有联机/多人交互收敛到 **代码 + 主 LLM 驱动的联机社交层**，
WT v3.1 与 MD v3 不改权重、不改词表；单机存档下新增逻辑全部短路（`meta.multiplayer = null`）。

## 分层

| 层 | 位置 | 联机职责 |
| --- | --- | --- |
| C# Mod 执行层 | `game_mod/` | 上报 `meta.multiplayer`（队友/多小屋/聊天/就绪框）、修多小屋建筑门坐标、导出全部室内；提供 `say / set_mode / wait_chat / follow / propose / sleep(house) / rest_in_bed` |
| WT v3.1 | `agent/grounding/` | 只处理单机标准语义；客机在自己小屋时由边界层把 `cur_map` 映射成 `FarmHouse`，在别人屋里直接拒绝 |
| MD v3 | `agent/motion/`、`agent/travel_md.py` | 用实时 `/world/location` 网格跨图/贴脸；热同步后自动认识新小屋 |
| 联机社交层 | `agent/social/` | `mp_sync`（热同步 + FarmHouse 边界）、`mp_services`（`mp_*` 能力）、`mp_director`（聊天分级/快回） |

## C# 状态面（`GET /state` → `meta.multiplayer`）

仅 `Context.IsMultiplayer` 时存在：

```json
{
  "is_host": true,
  "mode": "hybrid",
  "home_map": "FarmHouse",
  "separate_wallets": false,
  "players": [{"name": "喵", "is_host": false, "is_me": true, "map": "Cabin_12", "pos": [5, 5],
                "in_bed": false, "health": 100, "max_health": 100}],
  "houses": [
    {"id": "host_house", "owner": "房主", "map": "FarmHouse", "door": [64, 15], "is_mine": false, "upgraded": 1},
    {"id": "cabin_1",    "owner": "喵",   "map": "Cabin_12",  "door": [52, 20], "is_mine": true,  "upgraded": 0}
  ],
  "chat_inbox": {"seq": 12, "unread": ["💬 房主（主机）对你说：在吗"], "awaiting_reply": true},
  "ready_check": {"active": false}
}
```

`houses[].id` 是稳定语义 ID（`host_house` / `cabin_N`），主 LLM 不需要面对随机 GUID。

## 联机能力（`goal_type="capability"`，全部绕过 WT）

| capability | 参数 | 说明 |
| --- | --- | --- |
| `mp_say` | `text` | 游戏聊天里说话（`thought` 队友看不到） |
| `mp_set_mode` | `mode` | 切换 `solo/hybrid/command`（会写回 Mod 配置） |
| `mp_meet_player` | `player?` | 跨图 + MD 贴近队友 |
| `mp_follow` | `player?`, `seconds?` | 跟随队友；有人说话自动停 |
| `mp_visit_house` | `house` | 进 `host_house` / `my_cabin` / 队友名对应的真实室内 |
| `mp_rest_in_bed` | `house?`, `seconds?` | 白天躺床回体力，不点睡觉 |
| `mp_sleep` | `house?`, `timeout?` | 回自己（或借睡别人）床上等全员，默认超时 420s |
| `mp_wait_chat` | `seconds?` | `command` 模式原地待命 |
| `mp_propose` | `player?` | 求婚（受 `multiplayer.allow_propose` 门控） |
| `mp_status` | — | 只读：在线队友/房子/模式 |

## 配置（`config.yml`）

```yaml
multiplayer:
  enabled: true
  default_mode: hybrid          # C# 没给模式时的兜底
  quick_chat_reply: true
  max_chat_replies_per_day: 30  # 独立预算，不占 max_llm_calls_per_day
  world_sync_interval_sec: 120
  p0_sleep_clock: 2420          # 联机提前回家等队友
  allow_propose: false
```

## 关键行为

- **热同步**：进档 / 跨天强制拉一次 `/world/world_graph` 与 `/world/location`
  （Farm + 全部小屋 + 当前图）；平时只在 Farm / 自己小屋 / FarmHouse 且超过
  `world_sync_interval_sec`（默认 120s）时刷新当前图，不再因为过门就整图重拉。
  覆盖 `WorldData._maps/_adj`，成功后才清空 `wt_index` 与 `world` 的作物/农田缓存。
  失败只记 `last_error`，不影响主循环。
- **WT 边界**：客机在自己小屋 → 喂给 WT 的地图改成 `FarmHouse`；WT 输出 `FarmHouse`
  目的地 → 执行前改回自己的小屋并清掉 `target_tile`（小屋布局不一定完全一致）。
  在别人屋里 → 不调 WT，返回 `go_map(map=Farm)` 或 `mp_visit_house` 的提示。
- **ReadyCheckDialog**：`ctl_ui` 最前面拦截，不调 LLM、绝不 `close_menu`（关掉会取消全员就绪）。
- **时间不暂停**：P0 强睡时间取 `min(agent.p0_sleep_clock, multiplayer.p0_sleep_clock)`；
  `sleep` 命令超时 420s；晕倒判定与逃生安全点把 `home_map` 和所有 `houses[].map` 算作安全室内。
- **聊天分级**：`solo` 不打断任务、异步快回；`hybrid` 闲聊快回、协作指令交主 LLM；
  `command` 收到聊天立刻交主 LLM，任务结束后按提示用 `mp_say` 汇报。

## 已知限制

- 在**别人**的小屋/房间里不走 WT（单机语义不成立），只能出门（`go_map`）或串门；屋内取箱子等
  需要具体原语的操作目前仍以自己家/公共地点为主。
- 聊天快回用独立线程调用主 LLM；面板下走 `llm_raw_fn`（`purpose=mp_quick_reply`，不占宏规划轮次、
  不按 MacroPlanResponse 解析），但 provider 若完全不支持并发仍可能与主规划请求重叠（不影响游戏动作）。
- Dashboard 实况卡尚未画联机队友/聊天流，但 `/api/state` 已经带 `controller.multiplayer`。

## 聊天链路（2026-12 修复）

`GET /state` 不再消费 `TakeChat()`（`Observer.Build(consumeChat: false)`），`chat_inbox` 读取一份
永不被清空的 `recentChat` 环形快照；`say` 走 `MainThread.Invoke → SayNow`，不占动作槽，钓鱼/走路/挖矿时
也能回复队友。读档时 `GameActions.ResetChat()` 清空缓冲，避免旧存档的话被当成新消息。

## 编译与部署

```powershell
$dotnet = 'D:\.MYGames\StardewValley\X0015_v1.6.15.0\X0015\game\Stardew Valley\_dotnet6\dotnet.exe'
& $dotnet build plugins\stardew_embodiment\game_mod\StardewEmbodiment.csproj -c Release `
  -p:GamePath='D:\.MYGames\StardewValley\X0015_v1.6.15.0\X0015\game\Stardew Valley' `
  -p:BaseIntermediateOutputPath="$env:TEMP\sdvbuild\obj\" -p:OutputPath="$env:TEMP\sdvbuild\bin\"
```

把 `bin\StardewEmbodiment.dll`（和 `.pdb`）覆盖到
`...\game\Stardew Valley\Mods\StardewEmbodiment\`。
