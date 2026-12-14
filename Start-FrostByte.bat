@echo off
setlocal
set "PROJ=%~dp0"
if "%PROJ:~-1%"=="\" set "PROJ=%PROJ:~0,-1%"
set "PYTHONPATH=%PROJ%\src"

title AntigravityFrostByte (frostbyte) Monitor ^& MITM Proxy
python -m frostbyte serve --port 8787 --mitm-port 8082 --launch-ide --kill-ide-on-exit --auto-cdp-login --cdp-refresh-minutes 5
