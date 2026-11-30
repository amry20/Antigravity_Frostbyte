@echo off
setlocal
set PROJ=D:\National Seismic Instrument\AI\Super RTK
set PYTHONPATH=%PROJ%\src
set CONFDIR=%LOCALAPPDATA%\rtk2\mitm
set PORT=8082

echo === rtk2 MITM context summarizer ===
echo proxy   : http://127.0.0.1:%PORT%
echo ledger  : %CONFDIR%\ledger.jsonl
echo.

rem Cek kalau proxy sudah jalan
powershell -NoProfile -Command "if (Test-NetConnection 127.0.0.1 -Port %PORT% -InformationLevel Quiet -WarningAction SilentlyContinue) { exit 0 } else { exit 1 }" >nul 2>&1
if %errorlevel%==0 (
    echo [ok] Proxy sudah berjalan di port %PORT% - tidak memulai duplikat.
) else (
    echo [..] Memulai mitmdump...
    start "rtk2-mitm-proxy" /min mitmdump -s "%PROJ%\tools\mitm\rtk2_mitm_addon.py" --set "confdir=%CONFDIR%" --listen-port %PORT% --set termlog_verbosity=warn
    timeout /t 4 /nobreak >nul
)

set HTTPS_PROXY=http://127.0.0.1:%PORT%
set HTTP_PROXY=http://127.0.0.1:%PORT%
set NO_PROXY=localhost,127.0.0.1
rem Node/Electron child processes (language server, MCP tools) do not use the
rem Windows cert store - point them at the mitmproxy CA explicitly (session-only).
set NODE_EXTRA_CA_CERTS=%CONFDIR%\mitmproxy-ca-cert.pem

set AGY=%LOCALAPPDATA%\Programs\Antigravity IDE\Antigravity IDE.exe
if exist "%AGY%" (
    echo [..] Meluncurkan Antigravity IDE lewat proxy...
    start "" "%AGY%"
) else (
    echo [!] Antigravity IDE tidak ditemukan di path default.
    echo     Set HTTPS_PROXY=http://127.0.0.1:%PORT% sendiri lalu jalankan Antigravity.
)

echo.
echo Selesai. Jendela ini bisa ditutup; proxy tetap jalan (jendela "rtk2-mitm-proxy").
echo Hentikan proxy: taskkill /IM mitmdump.exe /F
echo Lihat hemat:   powershell Get-Content "%CONFDIR%\ledger.jsonl" -Tail 10
pause
