@echo off
rem Transcript of the last recorded meeting, both sides. Run it after the meeting.
cd /d "%~dp0"
venv\Scripts\python.exe transcribe_meeting.py
pause
