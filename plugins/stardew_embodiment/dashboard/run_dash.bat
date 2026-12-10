@echo off
chcp 65001 >nul
set "SCRIPT_DIR=%~dp0"
pushd "%SCRIPT_DIR%..\..\.." >nul
set "ROOT=%CD%"
popd >nul
start "" /min "%ROOT%\runtime\311\python.exe" "%ROOT%\plugins\stardew_embodiment\dashboard\server.py"
