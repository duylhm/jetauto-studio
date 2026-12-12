[CmdletBinding()]
param(
    [Parameter(Mandatory = $false)]
    [string]$RobotHost = "",

    [Parameter(Mandatory = $false)]
    [int]$Port = 22,

    [Parameter(Mandatory = $false)]
    [string]$IdentityFile = "",

    [Parameter(Mandatory = $false)]
    [string]$RemoteDir = "~/jetauto_studio_agent",

    [Parameter(Mandatory = $false)]
    [string]$ManifestOut = "",

    [Parameter(Mandatory = $false)]
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RobotSideDir = $PSScriptRoot
$RepoRoot = Split-Path -Parent $RobotSideDir

$GitCommit = (& git -C $RepoRoot rev-parse HEAD 2>$null)
if ($LASTEXITCODE -ne 0 -or [string]::IsNullOrWhiteSpace("$GitCommit")) {
    throw "Failed to resolve current git commit SHA from '$RepoRoot'."
}
$GitCommit = "$GitCommit".Trim()

$PyFiles = @(Get-ChildItem -Path $RobotSideDir -Filter "*.py" -File | Sort-Object -Property Name)
if ($PyFiles.Count -eq 0) {
    throw "No Python modules found directly under '$RobotSideDir'."
}

$FilesManifest = [ordered]@{}
foreach ($file in $PyFiles) {
    $hashObj = Get-FileHash -Path $file.FullName -Algorithm SHA256
    $FilesManifest[$file.Name] = [ordered]@{
        sha256     = $hashObj.Hash.ToLowerInvariant()
        size_bytes = [int64]$file.Length
    }
}

$ManifestPayload = [ordered]@{
    schema_version  = "1.0"
    git_commit      = $GitCommit
    deployed_at_utc = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    remote_dir      = $RemoteDir
    files           = $FilesManifest
}

$ManifestJson = $ManifestPayload | ConvertTo-Json -Depth 6

$TempManifestCleanup = $false
if (-not [string]::IsNullOrWhiteSpace($ManifestOut)) {
    $ResolvedManifestPath = $ManifestOut
    $ManifestParent = Split-Path -Parent $ResolvedManifestPath
    if (-not [string]::IsNullOrWhiteSpace($ManifestParent) -and -not (Test-Path $ManifestParent)) {
        New-Item -ItemType Directory -Path $ManifestParent -Force | Out-Null
    }
}
else {
    $ResolvedManifestPath = Join-Path ([System.IO.Path]::GetTempPath()) ("jetauto_deploy_manifest_" + [guid]::NewGuid().ToString("N") + ".json")
    $TempManifestCleanup = $true
}

try {
    [System.IO.File]::WriteAllText($ResolvedManifestPath, $ManifestJson + [Environment]::NewLine, [System.Text.UTF8Encoding]::new($false))

    if ($DryRun.IsPresent) {
        Write-Output "DRY RUN OK: Manifest written to '$ResolvedManifestPath' ($($PyFiles.Count) files, commit $GitCommit)."
        exit 0
    }

    if ([string]::IsNullOrWhiteSpace($RobotHost)) {
        throw "Parameter -RobotHost (e.g. 'jetauto@192.168.149.1') is required unless -DryRun is set."
    }

    $SshArgs = @("-p", "$Port")
    $ScpArgs = @("-P", "$Port")
    if (-not [string]::IsNullOrWhiteSpace($IdentityFile)) {
        $SshArgs += @("-i", $IdentityFile)
        $ScpArgs += @("-i", $IdentityFile)
    }

    & ssh @SshArgs $RobotHost "mkdir -p $RemoteDir"
    if ($LASTEXITCODE -ne 0) {
        throw "ssh mkdir failed on '$RobotHost' (exit $LASTEXITCODE)."
    }

    $UploadSources = @($PyFiles | ForEach-Object { $_.FullName })
    & scp @ScpArgs @UploadSources "${RobotHost}:${RemoteDir}/"
    if ($LASTEXITCODE -ne 0) {
        throw "scp upload of robot_side/*.py failed (exit $LASTEXITCODE)."
    }

    & scp @ScpArgs $ResolvedManifestPath "${RobotHost}:${RemoteDir}/deploy_manifest.json"
    if ($LASTEXITCODE -ne 0) {
        throw "scp upload of deploy_manifest.json failed (exit $LASTEXITCODE)."
    }

    & ssh @SshArgs $RobotHost "/usr/bin/python3 -m py_compile $RemoteDir/*.py"
    if ($LASTEXITCODE -ne 0) {
        throw "Remote Python 3.6 py_compile check failed on '$RobotHost' (exit $LASTEXITCODE)."
    }

    Write-Output "DEPLOY OK: $($PyFiles.Count) modules verified via /usr/bin/python3 -m py_compile on '$RobotHost' (commit $GitCommit)."
}
finally {
    if ($TempManifestCleanup -and (Test-Path $ResolvedManifestPath)) {
        Remove-Item -Path $ResolvedManifestPath -Force -ErrorAction SilentlyContinue
    }
}
