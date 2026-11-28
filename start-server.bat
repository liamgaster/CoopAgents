@echo off
cd /d "%~dp0"
python -m coopagents serve --host 0.0.0.0 --port 8765
pause
