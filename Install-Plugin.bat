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

echo [1/3] Checking/installing frostbyte package (editable mode)...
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
echo [2/3] Installing plugin to %%USERPROFILE%%\.gemini\config\plugins\frostbyte...
python -m frostbyte install-plugin
if errorlevel 1 (
    echo.
    echo [ERROR] Failed to install plugin.
    pause
    exit /b 1
)

echo.
echo [3/3] Running frostbyte doctor...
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
