$ErrorActionPreference = 'Continue'
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$pidFile = Join-Path $dir 'gemini-web2api.pid'
$killed = @()

if (Test-Path $pidFile) {
    $raw = (Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
    if ($raw -and $raw.Trim() -match '^\d+$') {
        $p = Get-Process -Id ([int]$raw.Trim()) -ErrorAction SilentlyContinue
        if ($p) {
            Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
            $killed += ("pid=" + $p.Id + " (" + $p.ProcessName + ")")
        }
    }
}

# fallback: kill whatever gemini-web2api process is still listening on 8081
$conns = Get-NetTCPConnection -LocalPort 8081 -State Listen -ErrorAction SilentlyContinue
foreach ($c in $conns) {
    $p = Get-Process -Id $c.OwningProcess -ErrorAction SilentlyContinue
    if ($p -and $p.ProcessName -like 'gemini-web2api*') {
        Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue
        $killed += ("pid=" + $p.Id + " (" + $p.ProcessName + ")")
    }
}

Remove-Item $pidFile -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 500

if ($killed.Count -gt 0) {
    Write-Host ("Stopped: " + ($killed -join ', '))
} else {
    Write-Host "Nothing to stop (gemini-web2api not running on 8081)."
}

$left = Get-NetTCPConnection -LocalPort 8081 -State Listen -ErrorAction SilentlyContinue
if ($left) {
    $p = Get-Process -Id $left[0].OwningProcess -ErrorAction SilentlyContinue
    Write-Host ("WARNING: port 8081 still in use by pid=" + $left[0].OwningProcess + " name=" + $p.ProcessName)
} else {
    Write-Host "Port 8081 is free."
}
