@echo off
rem Same Python lookup as the Electron app: this folder's venv, then the repo venv, then PATH.
cd /d "%~dp0"
set "PYTHON=python"
if exist "..\venv\Scripts\python.exe" set "PYTHON=..\venv\Scripts\python.exe"
if exist "venv\Scripts\python.exe" set "PYTHON=venv\Scripts\python.exe"
set INTERVIEW_COPILOT_WS_PORT=8015
start "Interview Copilot Overlay Server" "%PYTHON%" server.py
timeout /t 3 > nul
start "" http://localhost/RealtimeSTT/example_interviewcopilot_overlay_improved/
