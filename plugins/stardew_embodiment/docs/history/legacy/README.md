# legacy

v3 重构后归档的旧模块/脚本，运行时不再引用：

- `game_knowledge.py`：v1 的商店营业时间/NPC 日程/宵禁查表；v3 改用
  `WorldData.shop_hours()`（真实世界图）和 `agent_controller` 的 P0/时间窗。
- `tool_names.py`：52 工具枚举；v3 主 LLM 不再选工具，动作由 WT 决定。
- `build_worldtranslator_dataset.py`：v1 WorldTranslator 数据集构建；v2/v3 用
  `tools/build_wt_v2_dataset.py`。

保留仅作历史对照，不要重新接入。
