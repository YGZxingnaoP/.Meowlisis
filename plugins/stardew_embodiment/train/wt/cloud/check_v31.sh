#!/bin/bash
set -e
cd /root/autodl-tmp/meowlisis_v3/code/plugin
/root/miniconda3/bin/python - <<'PY'
from transformers import AutoTokenizer
import hashlib, json
a = AutoTokenizer.from_pretrained('/root/autodl-tmp/meowlisis_v3/models/Qwen3-1.7B', trust_remote_code=True)
b = AutoTokenizer.from_pretrained('/root/autodl-tmp/meowlisis_v3/models/Qwen3-14B-AWQ-tokenizer', trust_remote_code=True)
print('vocab sizes', len(a.get_vocab()), len(b.get_vocab()))
print('template equal', a.chat_template == b.chat_template, 'lens', len(a.chat_template or ''), len(b.chat_template or ''))
msgs = [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'u'},
        {'role': 'assistant', 'content': '{"primitive_cmd":"fish"}'}]
ta = a.apply_chat_template(msgs, tokenize=False, add_generation_prompt=False, enable_thinking=False)
tb = b.apply_chat_template(msgs, tokenize=False, add_generation_prompt=False, enable_thinking=False)
print('rendered equal', ta == tb, 'len', len(ta), len(tb))
ia = a(ta, add_special_tokens=False)['input_ids']
ib = b(tb, add_special_tokens=False)['input_ids']
print('token ids equal', ia == ib, len(ia), len(ib))
PY
