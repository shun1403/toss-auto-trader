@echo off
rem toss-auto-trader one-click setup
rem Double-click this file. It asks for administrator permission, then runs scripts\setup.ps1.
cd /d "%~dp0"
net session >nul 2>&1
if %errorlevel% neq 0 (
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\setup.ps1" 
echo.
pause
