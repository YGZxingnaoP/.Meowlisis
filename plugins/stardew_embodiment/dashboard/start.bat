@echo off
chcp 65001 >nul
setlocal EnableExtensions

rem ============================================================
rem  星露谷数字人 · 一键启动（llama.cpp WT + 调试面板）
rem  双击运行；不会卡住，启动完 5 秒后窗口自动关
rem  需要停止：运行同目录 stop.bat
rem ============================================================

set "SCRIPT_DIR=%~dp0"
pushd "%SCRIPT_DIR%..\..\.." >nul
set "ROOT=%CD%"
popd >nul

set "PY=%ROOT%\runtime\311\python.exe"
set "PLUGIN=%ROOT%\plugins\stardew_embodiment"
set "LLAMA_DIR=%PLUGIN%\tools\llama.cpp"
set "CKPT=%PLUGIN%\checkpoints"

echo ============================================================
echo   星露谷数字人 · 启动中
echo ============================================================
echo.

if not exist "%PY%"                  ( echo [错误] 找不到 python: %PY% & goto :end )
if not exist "%LLAMA_DIR%\llama-server.exe" ( echo [错误] 缺少 llama-server.exe & goto :end )
if not exist "%CKPT%\Qwen3-1.7B-GGUF\Qwen3-1.7B-Q8_0.gguf" ( echo [错误] 缺少 GGUF 基座 & goto :end )
if not exist "%CKPT%\wt_v31_lora_cloud\model\wt31-lora.gguf" ( echo [错误] 缺少 GGUF LoRA（WT v3.1） & goto :end )

echo [1/3] 结束旧进程 ...
taskkill /IM llama-server.exe /F >nul 2>&1
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -like '*dashboard\\server.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" >nul 2>&1
timeout /t 1 /nobreak >nul

echo [2/3] 启动 WT v3.1（llama.cpp Q8_0 + wt31 LoRA :8089）...
pushd "%CKPT%"
start "WT-llama.cpp" /min "%LLAMA_DIR%\llama-server.exe" -m "Qwen3-1.7B-GGUF\Qwen3-1.7B-Q8_0.gguf" --lora-scaled "wt_v31_lora_cloud\model\wt31-lora.gguf:1.0" -ngl 99 -c 4096 --host 127.0.0.1 --port 8089 --jinja -np 1
popd

echo [3/3] 启动面板（:8767）...
start "Stardew-Dashboard" /min "%PY%" "%PLUGIN%\dashboard\server.py"

timeout /t 8 /nobreak >nul
start "" "http://127.0.0.1:8767/"
echo.
echo 完成：面板 http://127.0.0.1:8767/ （浏览器已打开）
echo 若页面显示 WT 未连接，等 10 秒刷新一次；停止用 stop.bat
echo.
:end
timeout /t 5 /nobreak >nul
endlocal
