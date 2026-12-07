# -*- coding: utf-8 -*-
"""让角色真的玩起来：起主 LLM → 宏计划 → WT 接地 → MD 执行 → 游戏。

用法（本机，游戏已开、WT 服务已开）：
    python scripts/play_game.py --instruction "去农场砍 3 棵树" --minutes 3
    python scripts/play_game.py --instruction "去河边钓鱼 3 次" --minutes 5

主 LLM 用工作区 config.yml 里的 deepseek（每轮一次调用，成本约 ¥0.0012）。
不加 --instruction 时由主 LLM 自己根据状态决定做什么。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
WORKSPACE = PLUGIN.parents[1]
sys.path.insert(0, str(PLUGIN))

from agent.agent_controller import StardewAgentController  # noqa: E402
from agent.executor_v2 import StardewExecutorV2  # noqa: E402
from agent.memory_manager import PluginMemoryManager  # noqa: E402
from agent.move_decision_v3 import MoveDecisionRunnerV3, MoveDecisionV3Service  # noqa: E402
from agent.rest_client import StardewRestClient  # noqa: E402
from agent.world_data import WorldData  # noqa: E402
from agent.world_translator_v2 import GroundedWorldIndex, WorldTranslatorV2Service  # noqa: E402

SAVE = "Test_453649310"


def load_llm(prefer: str = "deepseek"):
    import yaml

    cfg = yaml.safe_load((WORKSPACE / "config.yml").read_text(encoding="utf-8"))
    llm = cfg.get("llm") or {}
    entry = llm.get(prefer) if isinstance(llm.get(prefer), dict) else None
    if entry is None:
        for name, val in llm.items():
            if isinstance(val, dict) and val.get("api_key") and val.get("base_url") and val.get("model"):
                entry, prefer = val, name
                break
    if not entry:
        return None, None
    api_key = entry.get("api_key")
    base_url = entry.get("base_url")
    model = entry.get("model")
    if not (api_key and base_url and model):
        return None, None
    from openai import OpenAI

    client = OpenAI(api_key=api_key, base_url=base_url, timeout=25.0, max_retries=0)

    def chat(messages):
        resp = client.chat.completions.create(model=model, messages=messages, temperature=0.4,
                                              max_tokens=1600, timeout=25.0)
        return resp.choices[0].message.content or ""

    return chat, f"{prefer}/{model}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--instruction", default="")
    ap.add_argument("--minutes", type=float, default=3.0)
    ap.add_argument("--endpoint", default="http://127.0.0.1:8089/v1/chat/completions")
    ap.add_argument("--save", default=SAVE)
    ap.add_argument("--interval", type=float, default=0.5)
    args = ap.parse_args()

    rest = StardewRestClient()
    if not rest.ping().get("save"):
        rest.load(args.save)
        for _ in range(40):
            try:
                if rest.state().get("ready"):
                    break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(1.0)

    world = WorldData().load()
    wt = WorldTranslatorV2Service(GroundedWorldIndex(world), endpoint_url=args.endpoint,
                                  model_name="qwen3-1.7b-wt")
    executor = StardewExecutorV2(rest, world)
    md = MoveDecisionV3Service(world, str(PLUGIN / "checkpoints" / "movedecision_v3" / "movedecision_2d.onnx"))
    executor.bind_move(MoveDecisionRunnerV3(rest, world, md))
    chat, llm_name = load_llm()
    print(f"[play] 主 LLM = {llm_name or '无（走确定性兜底计划）'}")

    ctl = StardewAgentController(rest, world, wt, executor, memory=PluginMemoryManager(),
                                 llm_chat_fn=chat, poll_interval=args.interval,
                                 config={"save_name": args.save})
    info = ctl.start_playing(args.save)
    print(f"[play] start_playing -> {json.dumps(info, ensure_ascii=False)}")
    if args.instruction:
        ctl.push_user_suggestion(args.instruction)
        print(f"[play] 指令：{args.instruction}")

    deadline = time.time() + args.minutes * 60.0
    last = ""
    try:
        while time.time() < deadline:
            time.sleep(2.0)
            snap = ctl.snapshot() if hasattr(ctl, "snapshot") else {}
            line = json.dumps(snap, ensure_ascii=False)[:260] if snap else ""
            if line and line != last:
                print(f"[{time.strftime('%H:%M:%S')}] {line}")
                last = line
    finally:
        ctl.stop_playing()
        ctl.stop_thread()
        led = ctl.ledger.summary() if hasattr(ctl, "ledger") else {}
        print(f"[play] 结束：{json.dumps(led, ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
