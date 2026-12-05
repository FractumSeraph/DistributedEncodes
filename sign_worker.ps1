<#
.SYNOPSIS
    Signs the current worker release (worker_template.py) with your release key
    and pushes the signature, so workers can verify the update.

.DESCRIPTION
    Run it from your clone of the repository (double-click sign_worker.bat), after
    a change to worker_template.py has been merged into main. It:
      1. fetches the latest main from GitHub into a clean temporary copy, so
         nothing in this folder (local edits, another branch, commits that were
         never pushed) can get in the way or be signed by mistake;
      2. checks that worker_template.py there has the exact bytes of main;
      3. signs it with ssh-keygen (asks for your key's passphrase);
      4. checks the signature against the key(s) built into the worker;
      5. commits worker_template.py.sig on top of main and pushes it.
    Then pull on the manager as usual. This folder is updated at the end when
    that is possible; when it is not, the signing has still worked.

.PARAMETER KeyFile
    Your private signing key (the file without .pub). By default the script
    looks for "FractumEncodes" in your .ssh folder, next to this script, in
    Documents and in Downloads, and asks if it finds none.

.PARAMETER NoPush
    Sign and check, but do not push: the signature is left in this folder as
    worker_template.py.sig for you to commit yourself.

.EXAMPLE
    .\sign_worker.ps1
    .\sign_worker.ps1 -KeyFile D:\keys\FractumEncodes
#>
param(
    [string]$KeyFile,
    [switch]$NoPush
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$Namespace = 'fractum-worker'
$Script = 'worker_template.py'
$Sig = "$Script.sig"

function Say($msg)  { Write-Host "[*] $msg" -ForegroundColor Cyan }
function Good($msg) { Write-Host "[+] $msg" -ForegroundColor Green }
$Work = $null      # the temporary copy of main (made below)
function Remove-Work {
    if ($Work -and (Test-Path -LiteralPath $Work)) {
        git worktree remove --force $Work
        if (Test-Path -LiteralPath $Work) { Remove-Item -LiteralPath $Work -Recurse -Force -ErrorAction SilentlyContinue }
        git worktree prune
    }
}
function Fail($msg) {
    Remove-Work
    Write-Host "[!] $msg" -ForegroundColor Red
    exit 1
}

# --- tools ------------------------------------------------------------------
foreach ($tool in 'git', 'ssh-keygen') {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        Fail "$tool was not found. Install Git for Windows (it includes both), or on Windows 10/11 add the 'OpenSSH Client' optional feature for ssh-keygen."
    }
}
if (-not (Test-Path -LiteralPath $Script)) {
    Fail "No $Script here. Put this script in your clone of the DistributedEncodes repository."
}

# --- key ----------------------------------------------------------------------
$homeDir = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }
if (-not $KeyFile) {
    $candidates = @(
        (Join-Path $homeDir '.ssh/FractumEncodes'),
        (Join-Path $PSScriptRoot 'FractumEncodes'),
        (Join-Path $homeDir 'Documents/FractumEncodes'),
        (Join-Path $homeDir 'Downloads/FractumEncodes')
    )
    $KeyFile = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
}
if (-not $KeyFile) {
    $KeyFile = (Read-Host "Path to your private signing key (the file without .pub)").Trim('"', ' ')
}
if (-not (Test-Path -LiteralPath $KeyFile)) { Fail "Key file not found: $KeyFile" }
if ($KeyFile.EndsWith('.pub')) { Fail "$KeyFile is the public key; give the private one (same name without .pub)." }
$KeyFile = (Resolve-Path -LiteralPath $KeyFile).Path
Say "Signing key: $KeyFile"

# Windows OpenSSH refuses a private key that other accounts can read
# ("UNPROTECTED PRIVATE KEY FILE"); limit it to you.
if ($IsWindows -or $env:OS -eq 'Windows_NT') {
    & icacls $KeyFile /inheritance:r /grant:r "$($env:USERNAME):(R)" | Out-Null
}

# --- latest main, in a clean temporary copy ------------------------------------
# Nothing below reads this folder's files or branch: the worker is signed from
# a fresh copy of origin/main, and the signature is committed on top of it.
Say "Getting the latest main from GitHub..."
git fetch origin main
if ($LASTEXITCODE -ne 0) { Fail "git fetch failed. Check the internet connection (and that this folder is a clone of the repository), then run this again." }
git worktree prune
$Work = Join-Path ([IO.Path]::GetTempPath()) ("fractum-sign-" + [Guid]::NewGuid().ToString('N').Substring(0, 8))
git worktree add --detach --quiet $Work origin/main
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath (Join-Path $Work $Script))) {
    Fail "Could not make a temporary copy of main in $Work."
}
$WorkScript = Join-Path $Work $Script
$WorkSig = Join-Path $Work $Sig

# --- exact bytes ----------------------------------------------------------------
# The file in the temporary copy must be byte for byte what main holds (and the
# manager serves): compare its hash with the one Git stores for main.
$want = (git rev-parse "origin/main:$Script").Trim()
$have = (git -C $Work hash-object --no-filters -- $Script).Trim()
if (-not $want -or $want -ne $have) {
    Fail "$Script was not checked out with the exact bytes of main (line endings?). Run 'git config core.autocrlf false' in this folder and run this again."
}
$text = [IO.File]::ReadAllText($WorkScript)
$version = [regex]::Match($text, '(?m)^WORKER_VERSION = "([^"]+)"').Groups[1].Value
if (-not $version) { Fail "Could not read WORKER_VERSION from $Script." }
$trusted = [regex]::Matches($text, '(?m)^\s*"(AAAAC3NzaC1lZDI1NTE5[A-Za-z0-9+/=]+)"') | ForEach-Object { $_.Groups[1].Value }
if (-not $trusted) { Fail "Could not find the trusted keys (UPDATE_SIGNING_KEYS) in $Script." }

# --- sign ---------------------------------------------------------------------
Say "Signing worker $version (ssh-keygen asks for your key's passphrase)..."
if (Test-Path -LiteralPath $WorkSig) { Remove-Item -LiteralPath $WorkSig }
& ssh-keygen -Y sign -f $KeyFile -n $Namespace $WorkScript
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $WorkSig)) { Fail "Signing failed (wrong passphrase?)." }

# --- verify against the keys the workers trust ----------------------------------
$allowed = [IO.Path]::GetTempFileName()
try {
    $trusted | ForEach-Object { "fractum ssh-ed25519 $_" } | Set-Content -LiteralPath $allowed -Encoding ascii
    # Feed the file's raw bytes on stdin (a PowerShell pipe would re-encode it).
    $out = [IO.Path]::GetTempFileName()
    $p = Start-Process -FilePath (Get-Command ssh-keygen).Source -NoNewWindow -Wait -PassThru `
        -ArgumentList @('-Y', 'verify', '-f', "`"$allowed`"", '-I', 'fractum', '-n', $Namespace, '-s', "`"$WorkSig`"") `
        -RedirectStandardInput $WorkScript -RedirectStandardOutput $out
    $msg = (Get-Content -LiteralPath $out -Raw)
    Remove-Item -LiteralPath $out -ErrorAction SilentlyContinue
    # ssh-keygen prints 'Good "fractum-worker" signature for ...' on success
    # (Windows PowerShell 5.1 can lose the exit code of a redirected process).
    $verified = ($msg -match '(?m)^Good "') -and ($p.ExitCode -eq 0 -or $null -eq $p.ExitCode)
    if (-not $verified) {
        Fail "The signature does not verify with the key(s) built into the worker. Is this the right key? ($msg)"
    }
    Good "Signature verified with the worker's built-in key."
} finally {
    Remove-Item -LiteralPath $allowed -ErrorAction SilentlyContinue
}

# --- commit and push --------------------------------------------------------------
if ($NoPush) {
    Copy-Item -LiteralPath $WorkSig -Destination (Join-Path $PSScriptRoot $Sig) -Force
    Remove-Work
    Good "Signed worker $version. The signature is in this folder as $Sig; commit and push it yourself."
    exit 0
}
git -C $Work add -- $Sig
git -C $Work diff --cached --quiet -- $Sig
if ($LASTEXITCODE -eq 0) {
    Remove-Work
    Good "Worker $version is already signed on GitHub; nothing to do. Pull on the manager if you have not yet."
    exit 0
}
git -C $Work commit --quiet -m "Sign worker $version" -- $Sig
if ($LASTEXITCODE -ne 0) { Fail "git commit failed. If Git asks who you are, run: git config user.name `"Your Name`"; git config user.email `"you@example.com`"" }
git -C $Work push origin HEAD:main
if ($LASTEXITCODE -ne 0) {
    Fail "git push failed. If Git asks you to sign in, run 'gh auth setup-git' once. If main changed in the last minute, just run this again."
}
Remove-Work
Good "Worker $version is signed and pushed. Now pull on the manager."

# --- bring this folder up to date (not needed for the signing) -----------------------
$branch = (git rev-parse --abbrev-ref HEAD).Trim()
$updated = $false
if ($branch -eq 'main') {
    Say "Updating this folder (a Git error here is harmless: the signature is already pushed)..."
    git pull --ff-only --quiet
    $updated = ($LASTEXITCODE -eq 0)
}
if (-not $updated) {
    Write-Host ""
    Say "This folder itself was not updated: it is on branch '$branch' with its own changes. That does not affect the signature."
    $changes = @(git status --short | Select-Object -First 8)
    if ($changes) {
        Say "Changed files here:"
        $changes | ForEach-Object { Write-Host "      $_" }
    }
    Say "To make this folder an exact copy of GitHub again (this DISCARDS the local changes listed above):"
    Write-Host "      git checkout main; git reset --hard origin/main"
}
