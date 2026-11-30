@echo off
setlocal
set "PROJ=%~dp0..\.."
for %%I in ("%PROJ%") do set "PROJ=%%~fI"
set PYTHONPATH=%PROJ%\src
set CONFDIR=%LOCALAPPDATA%\frozenbyte\mitm
set PORT=8082

echo === AntigravityFrozenByte MITM context summarizer ===
echo proxy   : http://127.0.0.1:%PORT%
echo ledger  : %CONFDIR%\ledger.jsonl
echo.

powershell -NoProfile -Command "if (Test-NetConnection 127.0.0.1 -Port %PORT% -InformationLevel Quiet -WarningAction SilentlyContinue) { exit 0 } else { exit 1 }" >nul 2>&1
if %errorlevel%==0 (
    echo [ok] Proxy already listening on port %PORT%.
) else (
    echo [..] Starting mitmdump...
    start "frozenbyte-mitm-proxy" /min mitmdump -s "%PROJ%\tools\mitm\frozenbyte_mitm_addon.py" --set "confdir=%CONFDIR%" --listen-port %PORT% --set termlog_verbosity=warn --allow-hosts "(.*\.)?googleapis\.com"
    timeout /t 4 /nobreak >nul
)

set HTTPS_PROXY=http://127.0.0.1:%PORT%
set HTTP_PROXY=http://127.0.0.1:%PORT%
set NO_PROXY=localhost,127.0.0.1
set NODE_EXTRA_CA_CERTS=%CONFDIR%\mitmproxy-ca-cert.pem

set AGY=%LOCALAPPDATA%\Programs\Antigravity IDE\Antigravity IDE.exe
if exist "%AGY%" (
    echo [..] Launching Antigravity IDE through proxy...
    start "" "%AGY%"
) else (
    echo [!] Antigravity IDE not found at default path.
    echo     Set HTTPS_PROXY=http://127.0.0.1:%PORT% and launch Antigravity manually.
)
