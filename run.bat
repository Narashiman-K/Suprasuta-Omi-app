@echo off
rem Starts Suprasuta Omi Recorder: tray icon + app in your browser at http://127.0.0.1:8765
cd /d "%~dp0app"
set "HF_HOME=%~dp0runtime\cache\hf"
start "" "%~dp0runtime\venv\Scripts\pythonw.exe" -m omirec
