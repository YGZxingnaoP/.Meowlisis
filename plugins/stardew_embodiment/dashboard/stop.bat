@echo off
chcp 65001 >nul
setlocal EnableExtensions

echo 停止 llama.cpp WT 服务与调试面板 ...
taskkill /IM llama-server.exe /F >nul 2>&1
powershell -NoProfile -Command "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.CommandLine -like '*dashboard\\server.py*' -or $_.CommandLine -like '*wt_server.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" >nul 2>&1
echo 完成（游戏 SMAPI 不受影响）。
endlocal
