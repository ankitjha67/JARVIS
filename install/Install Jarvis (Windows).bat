@echo off
rem Double-click to install Jarvis for the current user. No administrator rights are needed.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0Install-Jarvis.ps1"
echo.
pause
