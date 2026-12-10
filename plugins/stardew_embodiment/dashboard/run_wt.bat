@echo off
chcp 65001 >nul
set "SCRIPT_DIR=%~dp0"
pushd "%SCRIPT_DIR%..\..\.." >nul
set "ROOT=%CD%"
popd >nul
pushd "%ROOT%\plugins\stardew_embodiment\checkpoints"
start "" /min "%ROOT%\plugins\stardew_embodiment\tools\llama.cpp\llama-server.exe" -m "Qwen3-1.7B-GGUF\Qwen3-1.7B-Q8_0.gguf" --lora-scaled "wt_v31_lora_cloud\model\wt31-lora.gguf:1.0" -ngl 99 -c 4096 --host 127.0.0.1 --port 8089 --jinja -np 1
popd
