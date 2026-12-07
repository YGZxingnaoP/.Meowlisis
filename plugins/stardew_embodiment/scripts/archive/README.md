# scripts/archive

这些是 v1/v2 时期的一次性诊断、门禁和模型验证脚本，已被 v3 的
`test_refactor_fast.py` / `test_stardew_plugin_e2e.py` 取代，或依赖已删除的
`arrive_primitive` 契约。保留仅作历史参考，不再作为运行时/验收入口。

当前入口：
- `scripts/play_game.py`：单指令真机冒烟
- `scripts/play_days.py`：多游戏日自主行动 + 用户干涉观察
- `scripts/test_refactor_fast.py`：离线快速验收
- `scripts/test_stardew_plugin_e2e.py`：插件/数据/门禁自检
- `scripts/trace_one_cycle.py`：一次决策的完整 trace
