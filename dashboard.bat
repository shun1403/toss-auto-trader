@echo off
rem Open the local dashboard (http://127.0.0.1:8765).
rem If the server is already running, this only opens the browser. Otherwise it starts the server in the
rem background (no console window) and then opens the browser. This window closes by itself and the
rem server keeps running.
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo .venv was not found. Run setup.bat first.
  pause
  exit /b 1
)
start "" ".venv\Scripts\pythonw.exe" -m toss_trader.control dashboard --ensure
