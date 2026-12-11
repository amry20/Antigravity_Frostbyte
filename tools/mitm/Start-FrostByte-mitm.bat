@echo off
setlocal
set "PROJ=%~dp0..\.."
for %%I in ("%PROJ%") do set "PROJ=%%~fI"
set PYTHONPATH=%PROJ%\src
set CONFDIR=%LOCALAPPDATA%\frostbyte\mitm
set PORT=8082

echo === AntigravityFrostByte MITM context summarizer ===
echo proxy   : http://127.0.0.1:%PORT%
echo ledger  : %CONFDIR%\ledger.jsonl
echo.

powershell -NoProfile -Command "if (Test-NetConnection 127.0.0.1 -Port %PORT% -InformationLevel Quiet -WarningAction SilentlyContinue) { exit 0 } else { exit 1 }" >nul 2>&1
if %errorlevel%==0 (
    echo [ok] Proxy already listening on port %PORT%.
) else (
    echo [..] Starting mitmdump...
    start "frostbyte-mitm-proxy" /min mitmdump -s "%PROJ%\tools\mitm\frostbyte_mitm_addon.py" --set "confdir=%CONFDIR%" --listen-port %PORT% --set termlog_verbosity=warn --allow-hosts "(.*\.)?(googleapis\.com|openai\.com|chatgpt\.com)"
    timeout /t 4 /nobreak >nul
)

set HTTPS_PROXY=http://127.0.0.1:%PORT%
set HTTP_PROXY=http://127.0.0.1:%PORT%
set NO_PROXY=localhost,127.0.0.1
set NODE_EXTRA_CA_CERTS=%CONFDIR%\mitmproxy-ca-cert.pem
set "CA_BUNDLE=%CONFDIR%\mitmproxy-ca-cert.pem"
python -c "from pathlib import Path; from frostbyte.supervisor import build_combined_ca_bundle; p = build_combined_ca_bundle(Path(r'%CONFDIR%')); print(p or '')" > "%TEMP%\fb_ca_bundle.txt" 2>nul
if exist "%TEMP%\fb_ca_bundle.txt" (
    set /p CA_BUNDLE=<"%TEMP%\fb_ca_bundle.txt"
    del "%TEMP%\fb_ca_bundle.txt" >nul 2>&1
)
if "%CA_BUNDLE%"=="" set "CA_BUNDLE=%CONFDIR%\mitmproxy-ca-cert.pem"
set CODEX_CA_CERTIFICATE=%CA_BUNDLE%
set SSL_CERT_FILE=%CA_BUNDLE%
set REQUESTS_CA_BUNDLE=%CA_BUNDLE%

set AGY=%LOCALAPPDATA%\Programs\Antigravity IDE\Antigravity IDE.exe
if exist "%AGY%" (
    echo [..] Launching Antigravity IDE through proxy...
    start "" "%AGY%"
) else (
    echo [!] Antigravity IDE not found at default path.
    echo     Set HTTPS_PROXY=http://127.0.0.1:%PORT% and launch Antigravity manually.
)
