param(
    [string]$TaskName = "XScan",
    [switch]$SkipTask
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $root
$cfg = Join-Path $root "config.json"

if (-not (Test-Path -LiteralPath $cfg)) {
    Copy-Item -LiteralPath (Join-Path $root "config.windows.example.json") -Destination $cfg
    Write-Host "Created config.json from config.windows.example.json."
    Write-Host "Edit config.json: fill Twitter/AI/Telegram keys, then run this script again."
    exit 0
}

$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pyCmd) {
    Write-Host "Python 3.10+ not found. Install it and enable 'Add python.exe to PATH', then retry."
    exit 1
}
$python = $pyCmd.Source
& $python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)"
if ($LASTEXITCODE -ne 0) {
    Write-Host "Python 3.10 or newer is required."
    exit 1
}

$env:XSCAN_CONFIG = $cfg
& $python (Join-Path $root "xscan.py") --check-config
if ($LASTEXITCODE -ne 0) {
    Write-Host "Config is not ready. Fill every PASTE_... placeholder in config.json and retry."
    exit 1
}

if ($SkipTask) {
    Write-Host "Config OK. Skipped scheduled task (-SkipTask)."
    exit 0
}

$pythonw = Join-Path (Split-Path -Parent $python) "pythonw.exe"
if (-not (Test-Path -LiteralPath $pythonw)) {
    Write-Warning "pythonw.exe not found next to python.exe; using python.exe."
    $pythonw = $python
}
$action = New-ScheduledTaskAction -Execute $pythonw -Argument ('"' + (Join-Path $root "xscan.py") + '" --run') -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Description "X Scan keyword scanner" -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Write-Host "Scheduled task '$TaskName' registered at logon for $env:USERNAME and started."
Write-Host "Log file: $(Join-Path $root 'logs\xscan.log')"
Write-Host "Stop: Stop-ScheduledTask -TaskName '$TaskName'"
