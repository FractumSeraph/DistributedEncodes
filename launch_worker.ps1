<#
.SYNOPSIS
    Fractum Worker Launcher (Production)
    - Silent startup.
    - No debug logs.
    - Launches worker in its own window.
#>

$ErrorActionPreference = "Stop"

# Work in the folder this script is in, so the settings and the worker are
# found again whatever folder it was started from.
if ($PSScriptRoot) { Set-Location -LiteralPath $PSScriptRoot }

Add-Type -AssemblyName Microsoft.VisualBasic
Add-Type -AssemblyName System.Windows.Forms

# --- Configuration ---
$ManagerUrl = "https://encode.fractumseraph.net/"
$WorkerUrl  = "$($ManagerUrl)dl/worker"
$ConfigFile = "worker_config.json"
$Config     = $null

function Show-Error($msg) {
    [System.Windows.Forms.MessageBox]::Show($msg, "Fractum Error", [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Error)
}

# --- 1. Load or Create Config ---
if (Test-Path $ConfigFile) {
    try {
        $rawJson = Get-Content $ConfigFile -Raw
        if ([string]::IsNullOrWhiteSpace($rawJson)) { throw "Empty File" }
        $Config = $rawJson | ConvertFrom-Json
    } catch {
        Remove-Item $ConfigFile -ErrorAction SilentlyContinue
    }
}

if (-not $Config) {
    $defUser = "Anonymous"
    $uPrompt = "Please enter the USERNAME of the person running the program.`n(e.g. 'FractumSeraph')`n`n[Click Cancel to Quit]"
    $uInput  = [Microsoft.VisualBasic.Interaction]::InputBox($uPrompt, "Fractum Setup (1/2)", $defUser)
    if ($uInput -eq "") { exit } 

    $defWorker = "Node-" + (Get-Random -Minimum 1000 -Maximum 9999)
    $wPrompt   = "Please enter a name for THIS COMPUTER.`n(e.g. 'LivingRoom-PC')`n`n[Click Cancel to Quit]"
    $wInput    = [Microsoft.VisualBasic.Interaction]::InputBox($wPrompt, "Fractum Setup (2/2)", $defWorker)
    if ($wInput -eq "") { exit }

    $Config = @{ username = $uInput; workername = $wInput }
    
    try {
        $jsonContent = $Config | ConvertTo-Json -Depth 2
        $fullPath = Join-Path (Get-Location) $ConfigFile
        [System.IO.File]::WriteAllText($fullPath, $jsonContent)
    } catch {
        Show-Error "Failed to save configuration file."
        exit
    }
}

# --- 2. Check Python ---
$pythonExists = $false
try {
    $ver = python --version 2>&1
    if ($ver -match "Python 3") { $pythonExists = $true }
} catch {}

if (-not $pythonExists) {
    [System.Windows.Forms.MessageBox]::Show("Python is missing.`n`nClick OK to install it automatically.`n(This may take 1-2 minutes.)", "Fractum Setup", [System.Windows.Forms.MessageBoxButtons]::OK, [System.Windows.Forms.MessageBoxIcon]::Information)
    try {
        $installer = "$env:TEMP\python_installer.exe"
        Invoke-WebRequest "https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe" -OutFile $installer -UseBasicParsing
        # For this user only: an all-users install needs administrator rights
        # and silently did nothing on a standard account.
        Start-Process -FilePath $installer -ArgumentList "/quiet InstallAllUsers=0 PrependPath=1 Include_test=0" -Wait
        $env:Path = [System.Environment]::GetEnvironmentVariable("Path","User") + ";" + [System.Environment]::GetEnvironmentVariable("Path","Machine")
        $ver = python --version 2>&1
        if (-not ($ver -match "Python 3")) { throw "Python is still missing" }
    } catch {
        Show-Error "Could not install Python automatically.`n`nInstall Python 3 from https://www.python.org (tick 'Add python.exe to PATH'), then start this again."
        exit
    }
}

# --- 3. Dependencies ---
try { python -m pip install requests --disable-pip-version-check | Out-Null } catch {}

# --- 4. Download Worker ---
# A worker already here decides whether the download may replace it: workers
# 3.17.0+ only accept a script signed by the project's key. (An older worker
# does not know --install-update; argparse then exits with 2 and the download
# is used as before.)
# Always download to a temporary name: a download cut off half-way must never
# become worker.py. A worker.py that is broken (left by such a download in an
# older version of this launcher) cannot judge the new one, so it is replaced.
try {
    Invoke-WebRequest $WorkerUrl -OutFile "worker.py.new" -UseBasicParsing
    $usable = $false
    if (Test-Path "worker.py") {
        try {
            python -m py_compile worker.py | Out-Null
            $usable = ($LASTEXITCODE -eq 0) -and ((Get-Item "worker.py").Length -gt 1000)
        } catch { $usable = $false }
    }
    if ($usable) {
        python worker.py --install-update worker.py.new --manager $ManagerUrl
        if ($LASTEXITCODE -eq 2 -and (Test-Path "worker.py.new")) {
            Move-Item -Force "worker.py.new" "worker.py"
        }
    } else {
        Move-Item -Force "worker.py.new" "worker.py"
    }
    if (Test-Path "worker.py.new") { Remove-Item -Force "worker.py.new" }
} catch {
    if (Test-Path "worker.py.new") { Remove-Item -Force "worker.py.new" -ErrorAction SilentlyContinue }
    if (-not (Test-Path "worker.py")) {
        Show-Error "Could not download worker script.`nCheck internet connection."
        exit
    }
}

# --- 5. Launch Worker ---
# This opens the worker in a standard console window and closes the launcher.
$CurrentDir = Get-Location
Start-Process python -ArgumentList "worker.py --manager $ManagerUrl --jobs auto" -WorkingDirectory $CurrentDir
