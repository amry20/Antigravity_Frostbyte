@echo off
setlocal
set "PROJ=%~dp0"
if "%PROJ:~-1%"=="\" set "PROJ=%PROJ:~0,-1%"
cd /d "%PROJ%"
set "PYTHONPATH=%PROJ%\src"

title AntigravityFrostByte - 1-Click Plugin Installer

echo ==================================================
echo  AntigravityFrostByte (frostbyte) Plugin Installer
echo ==================================================
echo.

echo [1/4] Checking/installing frostbyte package (editable mode)...
python -m pip show frostbyte >nul 2>&1
if errorlevel 1 (
    python -m pip install --no-build-isolation -e "%PROJ%"
    if errorlevel 1 (
        python -m pip install -e "%PROJ%"
        if errorlevel 1 (
            echo.
            echo [ERROR] Failed to install frostbyte package. Make sure Python 3.11+ and pip are on PATH.
            pause
            exit /b 1
        )
    )
) else (
    echo       frostbyte package is already installed.
)

echo.
echo [2/4] Checking/installing mitmproxy (mitmdump)...
where mitmdump >nul 2>&1
if errorlevel 1 (
    echo       mitmdump not found on PATH. Installing mitmproxy...
    python -m pip install mitmproxy
    if errorlevel 1 (
        echo.
        echo [WARNING] Failed to install mitmproxy automatically.
        echo           MITM proxy will be skipped unless mitmdump is installed and on PATH.
    )
) else (
    echo       mitmdump is already available on PATH.
)

echo.
echo [3/4] Installing plugin and MCP server for Antigravity + OpenAI Codex...
python -m frostbyte install-plugin --all
if errorlevel 1 (
    echo.
    echo [ERROR] Failed to install plugin.
    pause
    exit /b 1
)

echo.
echo [4/4] Running frostbyte doctor...
python -m frostbyte doctor
if errorlevel 1 (
    echo.
    echo [WARNING] frostbyte doctor reported issues. Check the output above.
    pause
    exit /b 1
)

echo.
echo ==================================================
echo  Done! Reload Antigravity IDE / Gemini CLI to activate.
echo ==================================================
pause
