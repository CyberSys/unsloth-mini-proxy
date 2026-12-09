#Requires -Version 5.1
[CmdletBinding()]
param(
    [int]$Port = 8890,
    [string]$Upstream = "http://127.0.0.1:8888",
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA "UnslothMiniProxy"),
    [switch]$NoAutostart,
    [switch]$NoFirewall,
    [switch]$NoStart,
    [switch]$Restart
)

$ErrorActionPreference = "Stop"

function Write-Step([string]$Message) {
    Write-Host "==> $Message" -ForegroundColor Cyan
}

Write-Step "Checking Python"
$python = $null
$candidates = @(
    "C:\Tools\Python313\python.exe",
    (Get-Command python.exe -ErrorAction SilentlyContinue).Source,
    (Get-Command python -ErrorAction SilentlyContinue).Source
)
foreach ($candidate in $candidates) {
    if ($candidate -and (Test-Path -LiteralPath $candidate)) {
        $python = $candidate
        break
    }
}
if (-not $python) {
    throw "Python not found. Install Python 3.10+ and add it to PATH."
}
& $python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)"
if ($LASTEXITCODE -ne 0) {
    throw "Python 3.10+ is required. Found: $python"
}
Write-Host "Python: $python"

Write-Step "Installing to $InstallDir"
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
Copy-Item -LiteralPath (Join-Path $PSScriptRoot "unsloth_mini_proxy.py") `
    -Destination (Join-Path $InstallDir "unsloth_mini_proxy.py") -Force

$launcher = Join-Path $InstallDir "unsloth-proxy.cmd"
$launcherLines = @(
    '@echo off',
    'setlocal',
    'set "UNSLOTH_PROXY_HOST=0.0.0.0"',
    "set ""UNSLOTH_PROXY_PORT=$Port""",
    "set ""UNSLOTH_UPSTREAM=$Upstream""",
    "set ""UNSLOTH_PROXY_URL=http://127.0.0.1:$Port""",
    'set "UNSLOTH_INDEX_PATH=%USERPROFILE%/.unsloth/studio/unsloth_api_index.json"',
    'set "UNSLOTH_LOG_PATH=%USERPROFILE%/.unsloth/studio/logs/unsloth_api_proxy.log"',
    'set "UNSLOTH_REFRESH_RETRY=90"',
    'set "UNSLOTH_REFRESH_ON_START=1"',
    'set "UNSLOTH_INDEX_TIMEOUT=1800"',
    'set "UNSLOTH_PROXY_TIMEOUT=600"',
    "set ""PY=$python""",
    'if not exist "%PY%" set "PY=python"',
    """%PY%"" ""$InstallDir\unsloth_mini_proxy.py"" %*"
)
Set-Content -LiteralPath $launcher -Value $launcherLines -Encoding ASCII

Write-Step "Updating user PATH"
$userPath = [Environment]::GetEnvironmentVariable("Path", "User")
$pathParts = @()
if ($userPath) {
    $pathParts = @($userPath.Split(';') | Where-Object { $_ -and $_.Trim() })
}
if ($pathParts -notcontains $InstallDir) {
    $pathParts += $InstallDir
    [Environment]::SetEnvironmentVariable("Path", ($pathParts -join ';'), "User")
    Write-Host "Added to user PATH: $InstallDir"
    Write-Host "Open a new terminal to use 'unsloth-proxy' from anywhere."
} else {
    Write-Host "Already present in user PATH: $InstallDir"
}

if (-not $NoAutostart) {
    Write-Step "Creating Startup shortcut"
    $startupDir = [Environment]::GetFolderPath("Startup")
    $shortcutPath = Join-Path $startupDir "Unsloth Mini Proxy.lnk"
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($shortcutPath)
    $shortcut.TargetPath = $launcher
    $shortcut.WorkingDirectory = $InstallDir
    $shortcut.WindowStyle = 7
    $shortcut.Description = "Unsloth Mini Proxy - instant model index"
    $shortcut.Save()
    Write-Host "Startup shortcut: $shortcutPath"
}

if (-not $NoFirewall) {
    Write-Step "Configuring firewall for TCP $Port"
    try {
        $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
        $principal = New-Object Security.Principal.WindowsPrincipal($identity)
        $isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
        if (-not $isAdmin) {
            Write-Warning "Not running as Administrator; skipping firewall rule. LAN clients may be blocked. Re-run install.ps1 as Administrator if needed."
        } else {
            $ruleName = "Unsloth Mini Proxy (TCP $Port)"
            $existingRule = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
            if (-not $existingRule) {
                New-NetFirewallRule -DisplayName $ruleName -Direction Inbound `
                    -Action Allow -Protocol TCP -LocalPort $Port -Profile Private,Domain | Out-Null
                Write-Host "Firewall rule added: $ruleName"
            } else {
                Write-Host "Firewall rule already exists: $ruleName"
            }
        }
    } catch {
        Write-Warning "Firewall setup failed: $_"
    }
}

if (-not $NoStart) {
    Write-Step "Starting proxy"
    if ($Restart) {
        $listeners = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
        foreach ($listener in $listeners) {
            $ownerId = $listener.OwningProcess
            $owner = Get-CimInstance Win32_Process -Filter "ProcessId=$ownerId" -ErrorAction SilentlyContinue
            if ($owner -and $owner.CommandLine -and $owner.CommandLine -like "*unsloth_mini_proxy.py*") {
                Stop-Process -Id $ownerId -Force -ErrorAction SilentlyContinue
                Write-Host "Stopped previous proxy PID $ownerId"
            }
        }
        Start-Sleep -Milliseconds 500
    }
    $busy = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    if ($busy) {
        Write-Warning "Port $Port is already in use; not starting a second instance. Re-run with -Restart to replace the old proxy."
    } else {
        Start-Process -FilePath $launcher -WindowStyle Minimized
        $ready = $false
        for ($attempt = 0; $attempt -lt 20; $attempt++) {
            Start-Sleep -Milliseconds 500
            try {
                $response = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/v1/models" -TimeoutSec 2
                Write-Host "Proxy is responding: $($response.data.Count) model(s) in index"
                $ready = $true
                break
            } catch {
                # The proxy binds before it talks to Unsloth, so this is just
                # Python startup time; keep polling briefly.
            }
        }
        if (-not $ready) {
            Write-Warning "Proxy did not answer yet. See $env:USERPROFILE\.unsloth\studio\logs\unsloth_api_proxy.log"
        }
    }
}

Write-Host ""
Write-Host "Installed."
Write-Host "  Local URL : http://127.0.0.1:$Port/v1"
Write-Host "  LAN URL   : http://<this-pc-ip>:$Port/v1"
Write-Host "  CLI       : unsloth-proxy status | list | refresh | load <model> | unload [model]"
Write-Host "  Uninstall : powershell -ExecutionPolicy Bypass -File `"$PSScriptRoot\uninstall.ps1`""
Write-Host ""
Write-Host "The proxy reads UNSLOTH_API_KEY from the environment or HKCU\Environment." -ForegroundColor DarkGray
Write-Host "No API key is written by this installer." -ForegroundColor DarkGray
