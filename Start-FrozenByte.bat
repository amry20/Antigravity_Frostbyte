@echo off
setlocal
set "PROJ=%~dp0"
if "%PROJ:~-1%"=="\" set "PROJ=%PROJ:~0,-1%"
set "PYTHONPATH=%PROJ%\src"

title Super RTK (rtk2) Monitor & MITM Proxy
python -m rtk2 serve --port 8787 --mitm-port 8082 --launch-ide
