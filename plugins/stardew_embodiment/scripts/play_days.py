# -*- coding: utf-8 -*-
"""真机多日观察：不预设每日脚本，先看 LLM 自主行动，再按时间注入用户干涉。

用法（游戏已开、存档可加载）：
    runtime\\311\\python.exe scripts\\play_days.py --minutes 45 --save Test_453649310
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.agent_controller import StardewAgentController  # noqa: E402
from agent.executor_v2 import StardewExecutorV2  # noqa: E402
from agent.memory_manager import PluginMemoryManager  # noqa: E402
from agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service  # noqa: E402
from agent.rest_client import StardewRestClient  # noqa: E402
from agent.world_data import WorldData  # noqa: E402
from agent.world_translator_v2 import GroundedWorldIndex, WorldTranslatorV2Service  # noqa: E402
from play_game import load_llm  # noqa: E402

DEFAULT_PLAN = [
    (1.0, "去镇上找潘妮聊聊天，问问她今天过得怎么样"),
    (3.0, "去杂货店买点当季种子，然后去农场开一块 5x6 的地种下"),
    (5.5, "去农场水边钓鱼 3 次"),
    (7.5, "去矿洞挖到第 5 层"),
    (9.5, "回家把背包里的东西出货，然后睡觉"),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=45.0)
    ap.add_argument("--save", default="Test_453649310")
    ap.add_argument("--interval", type=float, default=0.5)
    args = ap.parse_args()

    rest = StardewRestClient()
    ping = rest.ping()
    if not ping.get("save"):
        rest.load(args.save)
        for _ in range(60):
            try:
                if rest.state().get("ready"):
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(1.0)
    world = WorldData().load()
    wt = WorldTranslatorV2Service(GroundedWorldIndex(world), endpoint_url="http://127.0.0.1:8089/v1/chat/completions", model_name="world-translator-v2")
    executor = StardewExecutorV2(rest, world)
    md = MoveDecisionV3Service(world, str(PLUGIN / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"))
    if md.available:
        executor.bind_move(MoveDecisionRunnerV3(rest, world, md))
    chat, llm_name = load_llm()
    memory = PluginMemoryManager()
    ctl = StardewAgentController(rest, world, wt, executor, memory=memory, llm_chat_fn=chat,
                                 poll_interval=args.interval, config={"save_name": args.save})
    info = ctl.start_playing(None)
    print(f"[days] start -> {info} | LLM={llm_name} | MD={md.available}", flush=True)
    if not info.get("ok"):
        return 1
    out_dir = PLUGIN / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / f"playtest_{time.strftime('%Y%m%d-%H%M%S')}.jsonl"
    log = log_path.open("a", encoding="utf-8")
    started = time.time()
    next_int = 0
    last_print = 0.0
    print(f"[days] log -> {log_path}", flush=True)
    try:
        while time.time() - started < args.minutes * 60.0:
            elapsed = (time.time() - started) / 60.0
            while next_int < len(DEFAULT_PLAN) and elapsed >= DEFAULT_PLAN[next_int][0]:
                _, text = DEFAULT_PLAN[next_int]
                next_int += 1
                ctl.push_user_suggestion(text)
                print(f"[days +{elapsed:.1f}m] 用户干涉：{text}", flush=True)
            now = time.time()
            if now - last_print >= 5.0:
                last_print = now
                snap = ctl.snapshot()
                row = {"t": round(elapsed, 2), "snap": snap}
                log.write(json.dumps(row, ensure_ascii=False) + "\n")
                log.flush()
                live = snap.get("live") or {}
                task = snap.get("task") or {}
                led = snap.get("ledger") or {}
                print(f"[days +{elapsed:.1f}m] {live.get('clock')} {live.get('location')} "
                      f"| {live.get('activity')} | goal={live.get('goal')} | "
                      f"task={task.get('kind') or '-'} {task.get('stop_reason') or ''} | "
                      f"llm={led.get('main_llm_calls')} wt={led.get('wt_calls')} "
                      f"tokens={led.get('prompt_tokens')}/{led.get('completion_tokens')}",
                      flush=True)
            time.sleep(2.0)
    finally:
        print(f"[days] stop ledger={ctl.ledger.summary()}", flush=True)
        ctl.stop_playing()
        ctl.stop_thread()
        memory.save()
        log.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
