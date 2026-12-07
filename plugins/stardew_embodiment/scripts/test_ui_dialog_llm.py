# -*- coding: utf-8 -*-
"""验证：对话框出现时，是不是由主 LLM 决策（complex_ui_action → dialogue/menu_click）。

步骤：
  1) 触发 sleep（会弹"今晚要睡了吗？"）
  2) 直接把控制器 tick 一次，看它有没有自己回答
  3) 打印 ledger 与会话状态
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent.agent_controller import StardewAgentController  # noqa: E402
from agent.executor_v2 import StardewExecutorV2  # noqa: E402
from agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service  # noqa: E402
from agent.rest_client import StardewRestClient  # noqa: E402
from agent.world_data import WorldData  # noqa: E402
from agent.world_translator_v2 import GroundedWorldIndex, WorldTranslatorV2Service  # noqa: E402
from play_game import load_llm  # noqa: E402


def menu(rest):
    return (rest.state().get("meta") or {}).get("menu") or {}


def main() -> int:
    rest = StardewRestClient()
    world = WorldData().load()
    wt = WorldTranslatorV2Service(GroundedWorldIndex(world),
                                  endpoint_url="http://127.0.0.1:8089/v1/chat/completions",
                                  model_name="qwen3-1.7b-wt")
    ex = StardewExecutorV2(rest, world)
    md = MoveDecisionV3Service(world, str(PLUGIN / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"))
    ex.bind_move(MoveDecisionRunnerV3(rest, world, md))
    chat, name = load_llm()
    print(f"[ui] 主 LLM = {name}")

    print("[ui] 触发 sleep：", str(rest.command("sleep", {}, timeout=120.0).get("result"))[:100])
    time.sleep(2.0)
    m = menu(rest)
    print("[ui] 当前界面:", json.dumps(m, ensure_ascii=False)[:200])
    if not m.get("type"):
        print("[ui] 没弹出界面，可能直接睡了；换 dialogue 场景再测")
        return 0

    ctl = StardewAgentController(rest, world, wt, ex, memory=None, llm_chat_fn=chat,
                                 poll_interval=1.0, config={})
    out = ctl.tick()
    print("[ui] tick ->", json.dumps(out, ensure_ascii=False)[:300])
    time.sleep(2.0)
    m2 = menu(rest)
    print("[ui] tick 后界面:", json.dumps(m2, ensure_ascii=False)[:200])
    print("[ui] ledger:", json.dumps(ctl.ledger.summary(), ensure_ascii=False))
    p = (rest.state().get("meta") or {}).get("player") or {}
    print("[ui] 位置/时间:", p.get("location"), (p.get("tile_x"), p.get("tile_y")),
          (rest.state().get("meta") or {}).get("game", {}).get("time"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
