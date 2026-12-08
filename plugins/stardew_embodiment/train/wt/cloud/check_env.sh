#!/bin/bash
set -e
cd /root/autodl-tmp/meowlisis_v3/code/plugin
/root/miniconda3/bin/python - <<'PY'
import sys
sys.path.insert(0, '.')
import agent.grounding
from agent.perception.world_data import get_world_data
w = get_world_data('/root/autodl-tmp/meowlisis_v3/datasets/real_world')
print('maps', len(w.map_names()), 'npcs', len(w.npcs), 'fishing', len(w.fishing))
import torch, transformers
print('torch', torch.__version__, 'transformers', transformers.__version__)
try:
    import vllm
    print('vllm', vllm.__version__)
except Exception as exc:
    print('vllm missing:', type(exc).__name__, exc)
PY
