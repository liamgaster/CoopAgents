@echo off
cd /d "%~dp0"
python -m coopagents gui
if errorlevel 1 pause
