[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet("backend_engineer", "frontend_engineer", "robot_ros_engineer", "qa_safety_reviewer")]
    [string]$Role,

    [Parameter(Mandatory = $false)]
    [string[]]$Paths = @(),

    [Parameter(Mandatory = $false)]
    [Alias("Base")]
    [string]$BaseRef = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RoleAllowlist = @{
    "backend_engineer"   = "^backend/"
    "frontend_engineer"  = "^frontend/"
    "robot_ros_engineer" = "^(profiles|robot_side)/"
    "qa_safety_reviewer" = "^docs/handoffs/qa-"
}

$CandidatePaths = [System.Collections.Generic.List[string]]::new()

if ($Paths.Count -gt 0) {
    foreach ($rawItem in $Paths) {
        if ([string]::IsNullOrWhiteSpace($rawItem)) {
            continue
        }
        foreach ($part in ($rawItem -split ",")) {
            $trimmed = $part.Trim()
            if (-not [string]::IsNullOrWhiteSpace($trimmed)) {
                $CandidatePaths.Add($trimmed)
            }
        }
    }
}
elseif (-not [string]::IsNullOrWhiteSpace($BaseRef)) {
    $repoRoot = Split-Path -Parent $PSScriptRoot
    $gitOutput = & git -C $repoRoot diff --name-only "$BaseRef...HEAD" 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Error "git diff failed for BaseRef '$BaseRef': $($gitOutput -join [Environment]::NewLine)"
        exit 1
    }
    foreach ($line in $gitOutput) {
        $trimmed = "$line".Trim()
        if (-not [string]::IsNullOrWhiteSpace($trimmed)) {
            $CandidatePaths.Add($trimmed)
        }
    }
}
else {
    Write-Error "Either -Paths or -BaseRef must be provided."
    exit 1
}

$allowPattern = $RoleAllowlist[$Role]
$offending = [System.Collections.Generic.List[string]]::new()

foreach ($p in $CandidatePaths) {
    $normalized = ($p -replace "\\", "/").Trim()
    if ($normalized.StartsWith("./")) {
        $normalized = $normalized.Substring(2)
    }
    if ($normalized -notmatch $allowPattern) {
        $offending.Add($normalized)
    }
}

if ($offending.Count -gt 0) {
    Write-Output "SCOPE VIOLATION for role '$Role' (allowed pattern: '$allowPattern'):"
    foreach ($badPath in $offending) {
        Write-Output "  - $badPath"
    }
    exit 1
}

Write-Output "SCOPE OK for role '$Role' ($($CandidatePaths.Count) path(s) checked against '$allowPattern')."
exit 0
