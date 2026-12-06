# -*- coding: utf-8 -*-
"""星露谷数字人 v2：GUI 配置面板 schema（纯数据，不 import 包内模块）。"""

PLUGIN = {
    "id": "stardew_embodiment",
    "title": "星露谷数字人 v2",
    "version": "2.0.0",
    "group": "game",
    "emoji": "\U0001F33E",
    "default_enabled": False,
}

FIELDS = [
    {"key": "enabled", "label": "启用星露谷数字人", "type": "check", "default": False,
     "help": "关闭后不会加载后台游玩循环，也不会响应星露谷控制工具"},
    {"key": "auto_start", "label": "加载后自动开始玩", "type": "check", "default": False,
     "help": "打开后插件加载即连游戏并开始语义链路；默认关闭，等用户明确说开始玩"},
    {"key": "game_rest_url", "label": "游戏执行层地址", "type": "text",
     "default": "http://127.0.0.1:8766",
     "help": "StardewEmbodiment Mod 的 REST 地址；必须是游戏内真实运行的 8766"},
    {"key": "poll_interval", "label": "状态轮询间隔（秒）", "type": "num", "default": 2.0,
     "min": 0.5, "max": 10.0, "step": 0.5,
     "help": "只在跨格/跨天/跨图/菜单变化时产生语义事件，不是每帧轮询"},
    {"key": "save_name", "label": "开始玩时读取的存档名", "type": "text", "default": "",
     "help": "留空则不自动读档；填写后只在用户明确开始玩时调用 /load"},
    {"key": "world_data_dir", "label": "真实世界数据目录", "type": "text", "default": "",
     "help": "留空使用插件目录下 datasets/real_world；由 tools/export_real_world.py 与 tools/export_world_v2.py 导出"},
    {"key": "llm_decision", "label": "让主 LLM 参与语义决策", "type": "check", "default": True,
     "help": "关闭后只用确定性兜底计划（仍走真实数据，不编坐标）"},
    {"key": "share_cooldown_sec", "label": "主动分享冷却（秒）", "type": "num", "default": 1800,
     "min": 60, "max": 86400, "step": 60,
     "help": "里程碑主动分享的最小间隔，防止刷屏"},
    {"key": "world_translator_url", "label": "WorldTranslator v2 推理地址", "type": "text", "default": "",
     "help": "例如 http://127.0.0.1:8089/v1/chat/completions（llama-server + json_schema/GBNF）；留空用确定性四态接地"},
    {"key": "world_translator_model", "label": "WorldTranslator 模型名", "type": "text", "default": "world-translator-v2"},
    {"key": "movedecision_onnx_path", "label": "MoveDecision v3 ONNX 路径", "type": "text", "default": "",
     "help": "留空则只用真实地图 A* 保底；模型只做局部动态决策，不替代确定性寻路"},
    {"key": "movedecision_mode", "label": "MoveDecision 模式", "type": "select",
     "options": [
         {"value": "astar", "label": "纯 A*（稳定保底）"},
         {"value": "hybrid", "label": "A* + 模型局部决策"},
         {"value": "model", "label": "模型逐步决策（需训练完成）"},
     ],
     "default": "astar"},
]
