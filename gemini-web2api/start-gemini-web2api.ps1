$ErrorActionPreference = 'Stop'
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$exe = Join-Path $dir 'gemini-web2api.exe'
$cfg = Join-Path $dir 'config.json'
$logDir = Join-Path $dir 'logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$outLog = Join-Path $logDir 'stdout.log'
$errLog = Join-Path $logDir 'stderr.log'
$pidFile = Join-Path $dir 'gemini-web2api.pid'

$existing = Get-NetTCPConnection -LocalPort 8081 -State Listen -ErrorAction SilentlyContinue
if ($existing) {
    $p = Get-Process -Id $existing[0].OwningProcess -ErrorAction SilentlyContinue
    Write-Host ("Already running: pid=" + $existing[0].OwningProcess + " name=" + $p.ProcessName + " (127.0.0.1:8081)")
    exit 0
}

# clear FrostByte MITM proxy env vars inherited from the machine so gemini.google.com goes direct
$env:HTTP_PROXY = ''
$env:HTTPS_PROXY = ''
$env:ALL_PROXY = ''
$env:NO_PROXY = ''

$proc = Start-Process -FilePath $exe -ArgumentList @('--config', ('"' + $cfg + '"')) -WorkingDirectory $dir `
    -WindowStyle Hidden -RedirectStandardOutput $outLog -RedirectStandardError $errLog -PassThru
Set-Content -Path $pidFile -Value $proc.Id -Encoding ASCII

Start-Sleep -Seconds 3
if ($proc.HasExited) {
    Write-Host ("Server exited immediately (code=" + $proc.ExitCode + ")")
    if (Test-Path $errLog) { Get-Content $errLog -Tail 40 }
    if (Test-Path $outLog) { Get-Content $outLog -Tail 40 }
    Remove-Item $pidFile -ErrorAction SilentlyContinue
    exit 1
}

$health = & curl.exe -sS --noproxy "*" -m 10 http://127.0.0.1:8081/ 2>&1
Write-Host ("Started pid=" + $proc.Id + " on http://127.0.0.1:8081")
Write-Host ("Health: " + ($health -join ' '))
if (Test-Path $errLog) {
    $recent = Get-Content $errLog -Tail 10 -ErrorAction SilentlyContinue
    if ($recent) { Write-Host "--- stderr (tail) ---"; $recent | ForEach-Object { Write-Host $_ } }
}

