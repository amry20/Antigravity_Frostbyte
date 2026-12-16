@echo off
title gemini-web2api stop
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop-gemini-web2api.ps1"
echo.
pause
