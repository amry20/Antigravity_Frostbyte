@echo off
set HTTP_PROXY=
set HTTPS_PROXY=
set ALL_PROXY=
set NO_PROXY=
cd /d "%~dp0"
.\gemini-web2api.exe --config config.json
