@echo off
setlocal
set "PROJ=%~dp0"
if "%PROJ:~-1%"=="\" set "PROJ=%PROJ:~0,-1%"
set "PYTHONPATH=%PROJ%\src"

title AntigravityFrozenByte (frozenbyte) Monitor & MITM Proxy
python -m frozenbyte serve --port 8787 --mitm-port 8082 --launch-ide
