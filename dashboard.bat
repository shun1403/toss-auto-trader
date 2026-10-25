@echo off
rem Open the local dashboard (http://127.0.0.1:8765). Keeps running in this window; close it to stop.
cd /d "%~dp0"
".venv\Scripts\toss-trader.exe" dashboard
pause
