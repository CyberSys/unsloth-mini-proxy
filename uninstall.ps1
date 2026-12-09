#Requires -Version 5.1
[CmdletBinding()]
param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "UnslothMiniProxy")
)

$ErrorActionPreference = "Continue"

Write-Host "Stopping Unsloth Mini Proxy processes..." -ForegroundColor Cyan
Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -and $_.CommandLine -like "*unsloth_mini_proxy.py*"
} | ForEach-Object {
    try {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop
        Write-Host "Stopped PID $($_.ProcessId)"
    } catch {
        Write-Warning "Could not stop PID $($_.ProcessId): $_"
    }
}

$launcher = Join-Path $InstallDir "unsloth-proxy.cmd"
$port = 8890
if (Test-Path -LiteralPath $launcher) {
    $match = Select-String -LiteralPath $launcher -Pattern 'UNSLOTH_PROXY_PORT=(\d+)' |
        Select-Object -First 1
    if ($match) {
        $port = [int]$match.Matches[0].Groups[1].Value
    }
}

$ruleName = "Unsloth Mini Proxy (TCP $port)"
try {
    $rule = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
    if ($rule) {
        $rule | Remove-NetFirewallRule
        Write-Host "Removed firewall rule: $ruleName"
    }
} catch {
    Write-Warning "Could not remove firewall rule: $_"
}

$startupDir = [Environment]::GetFolderPath("Startup")
$shortcutPath = Join-Path $startupDir "Unsloth Mini Proxy.lnk"
if (Test-Path -LiteralPath $shortcutPath) {
    Remove-Item -LiteralPath $shortcutPath -Force
    Write-Host "Removed startup shortcut: $shortcutPath"
}

$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
if ($userPath) {
    $parts = @($userPath.Split(';') | Where-Object {
        $_ -and $_.Trim() -and ($_ -ne $InstallDir)
    })
    [Environment]::SetEnvironmentVariable("Path", ($parts -join ';'), "User")
    Write-Host "Removed from user PATH: $InstallDir"
}

if (Test-Path -LiteralPath $InstallDir) {
    Remove-Item -LiteralPath $InstallDir -Recurse -Force
    Write-Host "Removed: $InstallDir"
}

Write-Host ""
Write-Host "Uninstalled. Client configs and the model index were not touched." -ForegroundColor Green
Write-Host "The index remains at: $env:USERPROFILE\.unsloth\studio\unsloth_api_index.json"
