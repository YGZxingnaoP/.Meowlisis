# -*- coding: utf-8 -*-
"""星露谷数字人：GUI 配置面板 schema（纯数据，不 import 包内模块）。"""

PLUGIN = {
    "id": "stardew_embodiment",
    "title": "星露谷数字人",
    "version": "1.0.0",
    "group": "game",
    "emoji": "\U0001F33E",
    "default_enabled": False,
}

FIELDS = [
    {"key": "enabled", "label": "启用星露谷数字人", "type": "check", "default": False,
     "help": "关闭后不会加载后台游玩循环，也不会响应星露谷控制工具"},
    {"key": "game_rest_url", "label": "游戏执行层地址", "type": "text",
     "default": "http://127.0.0.1:8766",
     "help": "StardewEmbodiment Mod 的 REST 地址；必须是游戏内真实运行的 8766，不是猜测的 WS"},
    {"key": "poll_interval", "label": "状态轮询间隔（秒）", "type": "num", "default": 2.0,
     "min": 0.5, "max": 10.0, "step": 0.5,
     "help": "只在跨格/跨天/跨图/菜单变化时产生语义事件，不是每帧轮询"},
    {"key": "save_name", "label": "开始玩时读取的存档名", "type": "text", "default": "",
     "help": "留空则不自动读档；填写后只在用户明确开始玩时调用 /load，不在游戏启动时自动读档"},
    {"key": "world_data_dir", "label": "真实世界数据目录", "type": "text", "default": "",
     "help": "留空使用插件目录下 datasets/real_world；目录由 tools/export_real_world.py 从游戏导出"},
    {"key": "llm_decision", "label": "让主 LLM 参与语义决策", "type": "check", "default": True},
    {"key": "decision_interval_sec", "label": "最短决策间隔（秒）", "type": "num", "default": 20,
     "min": 1, "max": 600, "step": 1,
     "help": "防止主 LLM 连续空转；事件驱动优先，不保证每秒都调用"},
    {"key": "proactive_share", "label": "允许高光主动分享", "type": "check", "default": True},
    {"key": "world_translator_url", "label": "WorldTranslator 推理地址", "type": "text", "default": "",
     "help": "例如 http://127.0.0.1:8001/v1/chat/completions；留空则用程序级确定性筛选"},
    {"key": "world_translator_model", "label": "WorldTranslator 模型名", "type": "text", "default": "worldtranslator"},
    {"key": "movedecision_onnx_path", "label": "MoveDecision ONNX 路径", "type": "text", "default": "",
     "help": "留空则只用真实地图 A* 保底；模型只做局部动态决策，不替代确定性寻路"},
    {"key": "movedecision_mode", "label": "MoveDecision 模式", "type": "select",
     "options": [
         {"value": "astar", "label": "纯 A*（稳定保底）"},
         {"value": "hybrid", "label": "A* + 模型局部决策"},
         {"value": "model", "label": "模型逐步决策（需训练完成）"},
     ],
     "default": "astar"},
]
