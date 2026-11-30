@echo off
setlocal
set "PROJ=%~dp0"
if "%PROJ:~-1%"=="\" set "PROJ=%PROJ:~0,-1%"
set "PYTHONPATH=%PROJ%\src"
set "CONFDIR=%LOCALAPPDATA%\rtk2\mitm"
set "MITM_PORT=8082"
set "UI_PORT=8787"

echo === Super RTK (rtk2) All-in-One Launcher ===
echo Proxy : http://127.0.0.1:%MITM_PORT%
echo UI    : http://127.0.0.1:%UI_PORT%
echo Ledger: %CONFDIR%\ledger.jsonl
echo.

rem 1. Jalankan MITM Proxy jika port 8082 belum aktif
powershell -NoProfile -Command "if (Test-NetConnection 127.0.0.1 -Port %MITM_PORT% -InformationLevel Quiet -WarningAction SilentlyContinue) { exit 0 } else { exit 1 }" >nul 2>&1
if %errorlevel%==0 (
    echo [ok] MITM Proxy sudah berjalan di port %MITM_PORT%.
) else (
    echo [..] Memulai MITM Proxy (port %MITM_PORT%^)...
    start "rtk2-mitm-proxy" /min mitmdump -s "%PROJ%\tools\mitm\rtk2_mitm_addon.py" --set "confdir=%CONFDIR%" --listen-port %MITM_PORT% --set termlog_verbosity=warn
    timeout /t 3 /nobreak >nul
)

rem 2. Jalankan Web Monitor UI jika port 8787 belum aktif
powershell -NoProfile -Command "if (Test-NetConnection 127.0.0.1 -Port %UI_PORT% -InformationLevel Quiet -WarningAction SilentlyContinue) { exit 0 } else { exit 1 }" >nul 2>&1
if %errorlevel%==0 (
    echo [ok] Web Monitor UI sudah berjalan di port %UI_PORT%.
) else (
    echo [..] Memulai Web Monitor UI (port %UI_PORT%^)...
    start "rtk2-monitor-ui" /min python -m rtk2 ui --no-open --port %UI_PORT% --mitm-port %MITM_PORT%
    timeout /t 2 /nobreak >nul
)

rem Buka Dashboard UI di browser default
start "" "http://127.0.0.1:%UI_PORT%/"

rem 3. Set proxy environment & luncurkan Antigravity IDE (jika belum jalan)
set "HTTPS_PROXY=http://127.0.0.1:%MITM_PORT%"
set "HTTP_PROXY=http://127.0.0.1:%MITM_PORT%"
set "NO_PROXY=localhost,127.0.0.1"
set "NODE_EXTRA_CA_CERTS=%CONFDIR%\mitmproxy-ca-cert.pem"

set "AGY=%LOCALAPPDATA%\Programs\Antigravity IDE\Antigravity IDE.exe"
if exist "%AGY%" (
    tasklist /FI "IMAGENAME eq Antigravity IDE.exe" 2>NUL | find /I "Antigravity IDE.exe" >NUL
    if errorlevel 1 (
        echo [..] Meluncurkan Antigravity IDE lewat proxy...
        start "" "%AGY%"
    ) else (
        echo [ok] Antigravity IDE sudah berjalan.
    )
) else (
    echo [!] Antigravity IDE tidak ditemukan di path default:
    echo     %AGY%
)

echo.
echo Selesai! Jendela ini boleh ditutup.
echo - Dashboard UI : http://127.0.0.1:%UI_PORT%/
echo - Stop MITM    : taskkill /IM mitmdump.exe /F
echo - Stop UI      : taskkill /FI "WINDOWTITLE eq rtk2-monitor-ui*" /F
pause
