@echo off
rem toss-auto-trader update (git pull + dependencies + service restart)
rem Double-click this file. It asks for administrator permission, then runs scripts\update.ps1.
cd /d "%~dp0"
net session >nul 2>&1
if %errorlevel% neq 0 (
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\update.ps1" 
echo.
pause
