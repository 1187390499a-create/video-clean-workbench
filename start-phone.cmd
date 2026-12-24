@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
python main.py gui --lan --port 8765 %*
if errorlevel 1 pause
