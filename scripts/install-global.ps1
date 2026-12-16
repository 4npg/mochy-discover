[CmdletBinding()]
param(
    [switch]$Uninstall,
    [string]$TargetDir = "",
    [string]$RepoRoot = "",
    [string]$UserPathOverride = ""
)

$ErrorActionPreference = "Stop"

function Resolve-RepoRoot {
    param([string]$Override)
    if (-not [string]::IsNullOrWhiteSpace($Override)) {
        $resolved = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Override.Trim().Trim('"'))
        return (Normalize-DirPath $resolved)
    }
    return (Split-Path -Parent $PSScriptRoot)
}

function Normalize-DirPath {
    param([string]$PathValue)
    if ([string]::IsNullOrWhiteSpace($PathValue)) {
        return ""
    }
    $trimmed = $PathValue.Trim().Trim('"')
    if ([string]::IsNullOrWhiteSpace($trimmed)) {
        return ""
    }
    try {
        $full = [System.IO.Path]::GetFullPath($trimmed)
    } catch {
        $full = $trimmed
    }
    if ($full.Length -gt 3) {
        return $full.TrimEnd('\', '/')
    }
    return $full
}

function Resolve-TargetScriptsDir {
    param(
        [string]$ExplicitDir,
        [string]$VenvPython,
        [bool]$UseUserPathOverride,
        [string]$UserPathValue
    )

    if (-not [string]::IsNullOrWhiteSpace($ExplicitDir)) {
        $trimmedExplicit = $ExplicitDir.Trim().Trim('"')
        if (-not (Test-Path -LiteralPath $trimmedExplicit -PathType Container)) {
            [Console]::Error.WriteLine("Target directory does not exist: $ExplicitDir")
            exit 1
        }
        $providerPath = (Resolve-Path -LiteralPath $trimmedExplicit).ProviderPath
        return (Normalize-DirPath $providerPath)
    }

    if ($UseUserPathOverride) {
        $userPathRaw = $UserPathValue
    } else {
        $userPathRaw = [Environment]::GetEnvironmentVariable("Path", "User")
    }

    $userEntries = @()
    if (-not [string]::IsNullOrWhiteSpace($userPathRaw)) {
        foreach ($entry in ($userPathRaw -split ';')) {
            $expanded = [Environment]::ExpandEnvironmentVariables($entry)
            $norm = Normalize-DirPath $expanded
            if (-not [string]::IsNullOrWhiteSpace($norm)) {
                $userEntries += $norm
            }
        }
    }

    if (Test-Path -LiteralPath $VenvPython -PathType Leaf) {
        try {
            $baseScripts = & $VenvPython -c "import pathlib, sys; print(pathlib.Path(sys.base_prefix) / 'Scripts')" 2>$null
            if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace($baseScripts)) {
                $normBaseScripts = Normalize-DirPath ([string]$baseScripts)
                if ((Test-Path -LiteralPath $normBaseScripts -PathType Container) -and ($userEntries -contains $normBaseScripts)) {
                    return $normBaseScripts
                }
            }
        } catch {
            # Fall back to scanning USER_PATH below
        }
    }

    foreach ($candidate in $userEntries) {
        $parentDir = Split-Path -Parent $candidate
        $siblingPython = if ([string]::IsNullOrWhiteSpace($parentDir)) { "" } else { Join-Path $parentDir "python.exe" }
        if (
            ($candidate -like "*Python*\Scripts") -and
            (Test-Path -LiteralPath $candidate -PathType Container) -and
            (-not [string]::IsNullOrWhiteSpace($siblingPython)) -and
            (Test-Path -LiteralPath $siblingPython -PathType Leaf)
        ) {
            return $candidate
        }
    }

    [Console]::Error.WriteLine("Could not locate an existing Python Scripts directory on Windows User PATH. Pass -TargetDir explicitly.")
    exit 1
}

$hasUserPathOverride = $PSBoundParameters.ContainsKey("UserPathOverride")
$resolvedRepo = Resolve-RepoRoot -Override $RepoRoot
$sourceExe = Join-Path $resolvedRepo ".venv\Scripts\mochy-discover.exe"
$venvPython = Join-Path $resolvedRepo ".venv\Scripts\python.exe"
$resolvedTarget = Resolve-TargetScriptsDir `
    -ExplicitDir $TargetDir `
    -VenvPython $venvPython `
    -UseUserPathOverride $hasUserPathOverride `
    -UserPathValue $UserPathOverride
$destExe = Join-Path $resolvedTarget "mochy-discover.exe"

if ($Uninstall) {
    if (Test-Path -LiteralPath $destExe -PathType Leaf) {
        Remove-Item -LiteralPath $destExe -Force
        Write-Output "Removed global launcher: $destExe"
    } else {
        Write-Output "Global launcher not present: $destExe"
    }
    exit 0
}

if (-not (Test-Path -LiteralPath $sourceExe -PathType Leaf)) {
    [Console]::Error.WriteLine("Missing .venv launcher: $sourceExe. Run 'python -m venv .venv' and '.\.venv\Scripts\pip install -e `".[dev]`"' first.")
    exit 1
}

Copy-Item -LiteralPath $sourceExe -Destination $destExe -Force
if (-not (Test-Path -LiteralPath $destExe -PathType Leaf)) {
    [Console]::Error.WriteLine("Failed to install launcher at: $destExe")
    exit 1
}

Write-Output "Installed global launcher: $destExe"
Write-Output "Run 'mochy-discover --version' or 'mochy-discover status' from any directory."
