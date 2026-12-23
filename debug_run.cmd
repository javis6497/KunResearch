@echo off
chcp 65001 >nul
title KunResearch Debug Console (No .log written)
cd /d "%~dp0"
echo Starting KunResearch in foreground console mode...
echo Press Ctrl+C to stop.
"%~dp0venv\Scripts\python.exe" -u "%~dp0main.py"
echo.
echo Exited with code %ERRORLEVEL%
pause
