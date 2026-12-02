@echo off
rem Same as run.bat but keeps a console window open with the log, for troubleshooting.
cd /d "%~dp0app"
set "HF_HOME=%~dp0runtime\cache\hf"
"%~dp0runtime\venv\Scripts\python.exe" -m omirec
pause
