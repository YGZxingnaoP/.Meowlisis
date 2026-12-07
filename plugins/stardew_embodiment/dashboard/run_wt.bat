@echo off
chcp 65001 >nul
cd /d "D:\.Meowlisis\plugins\stardew_embodiment\checkpoints"
start "" /min "..\tools\llama.cpp\llama-server.exe" -m "Qwen3-1.7B-GGUF\Qwen3-1.7B-Q8_0.gguf" --lora-scaled "wt_v2_lora_r3\wt_r3_lora.gguf:1.0" -ngl 99 -c 4096 --host 127.0.0.1 --port 8089 --jinja -np 1
