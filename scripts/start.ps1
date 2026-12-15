[CmdletBinding()]
param(
    [switch]$NoBrowser,
    [switch]$SmokeTest,
    [int]$StartupTimeoutSec = 30
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$venvPython = Join-Path $repoRoot ".venv\Scripts\python.exe"
$backendEntry = Join-Path $repoRoot "scripts\run_backend.py"
$viteBin = Join-Path $repoRoot "frontend\node_modules\vite\bin\vite.js"
$viteConfig = Join-Path $repoRoot "frontend\vite.config.ts"

if (-not (Test-Path -LiteralPath $venvPython)) {
    throw "Missing Python virtualenv at '$venvPython'."
}
if (-not (Test-Path -LiteralPath $viteBin)) {
    throw "Missing Vite binary at '$viteBin'. Run 'pnpm --dir frontend install' first."
}

function Stop-ProcessTreeSafe {
    param([System.Diagnostics.Process]$Process)
    if ($null -eq $Process) { return }
    try {
        if (-not $Process.HasExited) {
            & taskkill.exe /PID $Process.Id /T /F *> $null
            $null = $Process.WaitForExit(3000)
        }
    }
    catch {
        try { Stop-Process -Id $Process.Id -Force -ErrorAction SilentlyContinue } catch {}
    }
}

function Wait-HttpOk {
    param(
        [Parameter(Mandatory = $true)][string]$Url,
        [hashtable]$Headers = @{},
        [System.Diagnostics.Process]$WatchProcess,
        [int]$TimeoutSec = 30
    )
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSec)
    while ([DateTime]::UtcNow -lt $deadline) {
        if ($null -ne $WatchProcess -and $WatchProcess.HasExited) {
            throw "Process '$($WatchProcess.ProcessName)' (PID $($WatchProcess.Id)) exited early with code $($WatchProcess.ExitCode) before '$Url' became ready."
        }
        try {
            $resp = Invoke-WebRequest -Uri $Url -Headers $Headers -Method Get -TimeoutSec 2 -UseBasicParsing
            if ($resp.StatusCode -eq 200) {
                return $resp
            }
        }
        catch {
            Start-Sleep -Milliseconds 250
        }
    }
    throw "Timed out after ${TimeoutSec}s waiting for 200 OK from '$Url'."
}

function Get-ExistingStudioHealth {
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:8000/api/system/health" -Method Get -TimeoutSec 1 -UseBasicParsing
        if ($resp.StatusCode -eq 200) {
            return ($resp.Content | ConvertFrom-Json)
        }
    }
    catch {
        return $null
    }
    return $null
}

function Get-AncestorPids {
    param([int]$StartPid)
    $all = @{}
    foreach ($p in (Get-CimInstance Win32_Process | Select-Object ProcessId, ParentProcessId)) {
        $all[[int]$p.ProcessId] = [int]$p.ParentProcessId
    }
    $ancestors = [System.Collections.Generic.HashSet[int]]::new()
    $cur = $StartPid
    while ($cur -gt 0 -and -not $ancestors.Contains($cur)) {
        [void]$ancestors.Add($cur)
        if ($all.ContainsKey($cur)) {
            $cur = $all[$cur]
        }
        else {
            break
        }
    }
    return $ancestors
}

function Stop-ExistingIdleStudio {
    param(
        [Parameter(Mandatory = $true)][string]$RepoRoot,
        [Parameter(Mandatory = $true)][object]$Health
    )
    $state = [string]$Health.safety_state
    if ($state -like "ARMED_*") {
        throw "JetAuto Lab Studio is currently $state (PID $($Health.pid)). Disarm the robot in the running session before launching again."
    }

    Write-Host "Found idle JetAuto Lab Studio instance (PID $($Health.pid), state=$state). Stopping old session..." -ForegroundColor Yellow

    $ancestors = Get-AncestorPids -StartPid $PID
    $repoEscaped = [regex]::Escape($RepoRoot)
    $targets = @(Get-CimInstance Win32_Process | Where-Object {
        -not $ancestors.Contains([int]$_.ProcessId) -and
        $null -ne $_.CommandLine -and
        $_.CommandLine -match $repoEscaped -and
        $_.CommandLine -match '(-File\s+["'']?[^"'']*scripts[\\/]start\.ps1|scripts[\\/]run_backend\.py|vite[\\/]bin[\\/]vite\.js)'
    })

    $pidsToStop = [System.Collections.Generic.HashSet[int]]::new()
    foreach ($proc in $targets) {
        [void]$pidsToStop.Add([int]$proc.ProcessId)
    }
    if ($null -ne $Health.pid -and -not $ancestors.Contains([int]$Health.pid)) {
        [void]$pidsToStop.Add([int]$Health.pid)
    }

    foreach ($targetPid in $pidsToStop) {
        try {
            & taskkill.exe /PID $targetPid /T /F *> $null
        }
        catch {}
    }

    $deadline = [DateTime]::UtcNow.AddSeconds(6)
    while ([DateTime]::UtcNow -lt $deadline) {
        if ($null -eq (Get-ExistingStudioHealth)) {
            Start-Sleep -Milliseconds 300
            return
        }
        Start-Sleep -Milliseconds 200
    }
    throw "Timed out waiting for previous JetAuto Lab Studio instance (PID $($Health.pid)) to exit."
}

$existingHealth = Get-ExistingStudioHealth
if ($null -ne $existingHealth) {
    if ($SmokeTest) {
        throw "Existing JetAuto Lab Studio instance is running (PID $($existingHealth.pid), state=$($existingHealth.safety_state)). Stop it before running -SmokeTest."
    }
    Stop-ExistingIdleStudio -RepoRoot $repoRoot -Health $existingHealth
}

$tokenBytes = [byte[]]::new(32)
[System.Security.Cryptography.RandomNumberGenerator]::Fill($tokenBytes)
$sessionToken = [System.Convert]::ToHexString($tokenBytes).ToLowerInvariant()

$backendProc = $null
$frontendProc = $null
$prevToken = $env:JETAUTO_SESSION_TOKEN
$prevPythonPath = $env:PYTHONPATH

try {
    Write-Host "Starting JetAuto Lab Studio Backend (127.0.0.1:8000, single worker, lockfile active)..." -ForegroundColor Cyan
    $env:JETAUTO_SESSION_TOKEN = $sessionToken
    $env:PYTHONPATH = "$repoRoot;$repoRoot\backend"

    $backendProc = Start-Process -FilePath $venvPython `
        -ArgumentList @($backendEntry) `
        -WorkingDirectory $repoRoot `
        -PassThru `
        -NoNewWindow

    # Do not pass JETAUTO_SESSION_TOKEN into Vite dev server environment.
    Remove-Item Env:\JETAUTO_SESSION_TOKEN -ErrorAction SilentlyContinue

    $healthResp = Wait-HttpOk -Url "http://127.0.0.1:8000/api/system/health" -WatchProcess $backendProc -TimeoutSec $StartupTimeoutSec
    $authResp = Wait-HttpOk -Url "http://127.0.0.1:8000/api/robot/status" `
        -Headers @{
            "Authorization" = "Bearer $sessionToken"
            "Origin"        = "http://127.0.0.1:5173"
        } `
        -WatchProcess $backendProc `
        -TimeoutSec 10

    $robotStatus = $authResp.Content | ConvertFrom-Json
    if ($robotStatus.safety_state -ne "DISARMED") {
        throw "Safety invariant violated: backend booted in state '$($robotStatus.safety_state)' instead of 'DISARMED'."
    }

    Write-Host "Starting JetAuto Lab Studio Frontend (http://127.0.0.1:5173)..." -ForegroundColor Cyan
    $frontendProc = Start-Process -FilePath "node" `
        -ArgumentList @($viteBin, "--config", $viteConfig, "--host", "127.0.0.1", "--port", "5173", "--strictPort") `
        -WorkingDirectory (Join-Path $repoRoot "frontend") `
        -PassThru `
        -NoNewWindow

    $uiResp = Wait-HttpOk -Url "http://127.0.0.1:5173/" -WatchProcess $frontendProc -TimeoutSec $StartupTimeoutSec
    $launchUrl = "http://127.0.0.1:5173/?token=$sessionToken"

    Write-Host ""
    Write-Host "============================================================" -ForegroundColor Green
    Write-Host " JetAuto Lab Studio v1 is READY" -ForegroundColor Green
    Write-Host " Backend API : http://127.0.0.1:8000 (Safety: $($robotStatus.safety_state))"
    Write-Host " Studio UI   : http://127.0.0.1:5173/"
    Write-Host " Press Ctrl+C in this window to disarm and stop all servers."
    Write-Host "============================================================" -ForegroundColor Green

    if ($SmokeTest) {
        if ($uiResp.Content -notmatch "root") {
            throw "Frontend HTML response did not contain expected root mount node."
        }
        Write-Host "SMOKE TEST PASSED (health=200, bearer+origin auth=200, safety_state=DISARMED, vite=200)." -ForegroundColor Green
        exit 0
    }

    if (-not $NoBrowser) {
        Start-Process $launchUrl | Out-Null
    }
    else {
        Write-Host "Open in browser: $launchUrl" -ForegroundColor Yellow
    }

    while (-not $backendProc.HasExited -and -not $frontendProc.HasExited) {
        Start-Sleep -Milliseconds 400
    }

    if ($backendProc.HasExited) {
        throw "Backend process exited unexpectedly with code $($backendProc.ExitCode)."
    }
    if ($frontendProc.HasExited) {
        throw "Frontend process exited unexpectedly with code $($frontendProc.ExitCode)."
    }
}
finally {
    Write-Host "`nShutting down JetAuto Lab Studio child processes..." -ForegroundColor Cyan
    Stop-ProcessTreeSafe -Process $frontendProc
    Stop-ProcessTreeSafe -Process $backendProc
    if ($null -eq $prevToken) {
        Remove-Item Env:\JETAUTO_SESSION_TOKEN -ErrorAction SilentlyContinue
    }
    else {
        $env:JETAUTO_SESSION_TOKEN = $prevToken
    }
    if ($null -eq $prevPythonPath) {
        Remove-Item Env:\PYTHONPATH -ErrorAction SilentlyContinue
    }
    else {
        $env:PYTHONPATH = $prevPythonPath
    }
}
