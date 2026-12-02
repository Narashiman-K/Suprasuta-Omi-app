@echo off
cd /d "%~dp0"
"%~dp0runtime\venv\Scripts\python.exe" -m pytest -q -p no:cacheprovider tests
pause
