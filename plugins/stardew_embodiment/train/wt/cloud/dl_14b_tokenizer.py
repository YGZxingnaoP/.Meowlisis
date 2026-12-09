from modelscope import snapshot_download

path = snapshot_download(
    "Qwen/Qwen3-14B-AWQ",
    local_dir="/root/autodl-tmp/meowlisis_v3/models/Qwen3-14B-AWQ-tokenizer",
    allow_patterns=["tokenizer*", "config.json", "generation_config.json", "chat_template*", "*.json"],
)
print("downloaded", path)
