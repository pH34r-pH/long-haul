<#
.SYNOPSIS
    Builds the per-user Windows bundle for Long Haul Home (the consumer app).

.DESCRIPTION
    Reproducible: the same source tree and the same inputs give byte-identical output. File order is sorted,
    timestamps are pinned to -SourceDateEpoch, and the manifest records a SHA-256 for every file.

    The bundle is a WHITELIST, not a copy-then-delete. It contains Long Haul Home, the provider Gateway and
    Manager Home reuses, and the small set of modules those import. It never contains:
      * bridge/            (Fleet, Azure ledger access, tailnet, remote deploy, "Contribute compute")
      * provider/lifecycle.py, provider/cli.py, Pi and T3 registration code
      * ~/.long-haul files, start_fleet.py, t3_provider.py
    A final audit fails the build if any operator code, Azure import or Fleet module sneaks in.

    Nothing here installs anything, signs anything or touches ~/.long-haul, T3 settings or any GPU. Signing and the
    LongHaulSetup.exe wrapper are separate steps that consume the output of this script.

.PARAMETER OutDir          Output folder (default: dist\home next to the repo root).
.PARAMETER Version         Version string recorded in the manifest.
.PARAMETER PythonEmbedZip  Optional path to python-3.12.x-embed-amd64.zip. Adds the embedded runtime and a windowless launcher.
.PARAMETER SitePackages    Optional folder of pre-installed pure dependencies (pydantic, PyYAML, ...) to copy beside the app.
.PARAMETER SourceDateEpoch Unix time used for every file timestamp (default 2026-01-01 UTC).
.PARAMETER StageOnly       Stage and audit, but do not create the zip.

.EXAMPLE
    powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-windows-home.ps1 -StageOnly -OutDir $env:TEMP\home-bundle
#>
[CmdletBinding()]
param(
    [string]$OutDir,
    [string]$Version = '0.1.0',
    [string]$PythonEmbedZip,
    [string]$SitePackages,
    [long]$SourceDateEpoch = 1767225600,
    [switch]$StageOnly
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$repo = Split-Path -Parent $PSScriptRoot
$src = Join-Path $repo 'src\long_haul'
if (-not $OutDir) { $OutDir = Join-Path $repo 'dist\home' }
$OutDir = [System.IO.Path]::GetFullPath($OutDir).TrimEnd('\', '/')
$pathRoot = ([System.IO.Path]::GetPathRoot($OutDir)).TrimEnd('\', '/')
$unsafeRoots = @(
    $pathRoot,
    ([System.IO.Path]::GetFullPath($repo)).TrimEnd('\', '/'),
    ([System.IO.Path]::GetFullPath($env:USERPROFILE)).TrimEnd('\', '/'),
    ([System.IO.Path]::GetFullPath($env:SystemRoot)).TrimEnd('\', '/'),
    ([System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath())).TrimEnd('\', '/')
) | Where-Object { $_ }
if ($unsafeRoots | Where-Object { $_.Equals($OutDir, [System.StringComparison]::OrdinalIgnoreCase) }) {
    throw "Refusing unsafe -OutDir path: $OutDir"
}
$stage = Join-Path $OutDir 'LongHaulHome'
$app = Join-Path $stage 'app'
$stamp = [DateTimeOffset]::FromUnixTimeSeconds($SourceDateEpoch).UtcDateTime

# ---------------------------------------------------------------- the whitelist (relative to src\long_haul)
# Everything Home needs to run, and nothing else. `tests\test_home_server.py` imports the staged copy to prove it is enough.
$Whole = @('home')   # the consumer app itself, including assets\
$Files = @(
    'models.py', 'ephemeral.py', 'memory.py', 'runtime.py', 'hardware.py', 'bounded_process.py', 'windows_bounded_process.py',
    'adapters\llama_cpp.py', 'adapters\llama_server.py', 'adapters\local_llama.py', 'local_launch.py',
    'discovery\__init__.py', 'discovery\accelerators.py', 'discovery\contracts.py', 'discovery\linux.py',
    'discovery\parsers.py', 'discovery\windows.py',
    'provider\__init__.py', 'provider\admission.py', 'provider\backends.py', 'provider\config.py',
    'provider\gateway.py', 'provider\harness.py', 'provider\layout.py'
)
# The package roots import nothing: no resource-policy evaluator, no Pi adapters, no work/Flash delivery ledger.
$SlimInit = "`"`"`"Long Haul (consumer bundle). Operator integrations are not part of this build.`"`"`"`n"
$SlimPackages = @('__init__.py', 'adapters\__init__.py')

# Path segments and file names that must never appear in the bundle.
$ForbiddenPaths = @('bridge', 'fleet', 'tailnet', 'host_contributor', 'remote_deploy', 'start_fleet.py', 't3_provider.py',
                    't3_settings.py', 'lifecycle.py#provider', 'cli.py#provider', 'pi_agent.py', 'pi_files.py', 'flash_azure.py',
                    'flash_gateway.py', 'flash_jobs.py', 'flash_sessions.py', 'flash_storage.py', 'flash_http.py', 'flash_delivery.py',
                    'contribute')

function Get-Rel([string]$root, [string]$full) { return $full.Substring($root.Length).TrimStart('\', '/').Replace('\', '/') }

function Copy-Pinned([string]$from, [string]$to) {
    $dir = Split-Path -Parent $to
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
    $bytes = [System.IO.File]::ReadAllBytes($from)
    if ($from -match '\.(py|css|js|html|md|txt|json|ps1)$') {   # one line-ending style so two machines agree
        $text = [System.Text.Encoding]::UTF8.GetString($bytes).Replace("`r`n", "`n")
        $bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes($text)
    }
    [System.IO.File]::WriteAllBytes($to, $bytes)
    (Get-Item -LiteralPath $to).LastWriteTimeUtc = $stamp
}

# ---------------------------------------------------------------- stage (never wipe arbitrary $OutDir)
if (-not (Test-Path -LiteralPath $OutDir)) { New-Item -ItemType Directory -Force -Path $OutDir | Out-Null }
if (Test-Path -LiteralPath $stage) {
    $hasEntries = @(Get-ChildItem -LiteralPath $stage -Force -ErrorAction SilentlyContinue).Count -gt 0
    $isOwnedStage = (Test-Path -LiteralPath (Join-Path $stage 'app\long_haul\home')) -or (Test-Path -LiteralPath (Join-Path $stage 'manifest.json'))
    if ($hasEntries -and -not $isOwnedStage) {
        throw "Refusing to clean non-empty staging directory not owned by Long Haul Home build: $stage"
    }
    Remove-Item -LiteralPath $stage -Recurse -Force
}
$zipPath = Join-Path $OutDir ("LongHaulHome-$Version-win-x64.zip")
if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
New-Item -ItemType Directory -Force -Path $app | Out-Null

$pkg = Join-Path $app 'long_haul'
New-Item -ItemType Directory -Force -Path $pkg | Out-Null
foreach ($slim in $SlimPackages) {
    $target = Join-Path $pkg $slim
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $target) | Out-Null
    [System.IO.File]::WriteAllText($target, $SlimInit, (New-Object System.Text.UTF8Encoding($false)))
    (Get-Item -LiteralPath $target).LastWriteTimeUtc = $stamp
}

foreach ($name in $Whole) {
    $root = Join-Path $src $name
    Get-ChildItem -LiteralPath $root -Recurse -File |
        Where-Object { $_.FullName -notmatch '__pycache__' -and $_.Extension -ne '.pyc' } |
        Sort-Object FullName |
        ForEach-Object { Copy-Pinned $_.FullName (Join-Path $pkg (Get-Rel $src $_.FullName)) }
}
foreach ($rel in ($Files | Sort-Object)) {
    $from = Join-Path $src $rel
    if (-not (Test-Path -LiteralPath $from)) { throw "Whitelisted file is missing from the source tree: $rel" }
    Copy-Pinned $from (Join-Path $pkg $rel)
}

if ($SitePackages) {
    $site = Join-Path $app 'site'
    Get-ChildItem -LiteralPath $SitePackages -Recurse -File |
        Where-Object { $_.FullName -notmatch '__pycache__' -and $_.Extension -ne '.pyc' } |
        Sort-Object FullName |
        ForEach-Object { Copy-Pinned $_.FullName (Join-Path $site (Get-Rel $SitePackages $_.FullName)) }
}

if ($PythonEmbedZip) {
    $runtime = Join-Path $stage 'runtime'
    Expand-Archive -LiteralPath $PythonEmbedZip -DestinationPath $runtime -Force
    $pth = Get-ChildItem -LiteralPath $runtime -Filter 'python*._pth' | Select-Object -First 1
    if (-not $pth) { throw 'The embedded Python zip has no python*._pth file.' }
    $zipName = ($pth.BaseName) + '.zip'
    [System.IO.File]::WriteAllText($pth.FullName, "$zipName`n.`n..\app`n..\app\site`nimport site`n", (New-Object System.Text.UTF8Encoding($false)))
    # A windowless launcher: pythonw.exe shows no console window.
    [System.IO.File]::WriteAllText((Join-Path $stage 'LongHaulHome.pyw'),
        "from long_haul.home.__main__ import main`nraise SystemExit(main())`n", (New-Object System.Text.UTF8Encoding($false)))
}

# ---------------------------------------------------------------- audit: refuse to ship operator code
$problems = New-Object System.Collections.Generic.List[string]
$staged = Get-ChildItem -LiteralPath $stage -Recurse -File | Where-Object { $_.FullName -notmatch '\\runtime\\|\\site\\' }
foreach ($file in $staged) {
    $rel = Get-Rel $stage $file.FullName
    $segments = $rel.ToLowerInvariant().Split('/')
    foreach ($bad in $ForbiddenPaths) {
        $parts = $bad.Split('#')
        if ($parts.Count -eq 2) {                       # file-in-folder rule, e.g. provider/lifecycle.py
            if ($segments[-1] -eq $parts[0] -and $segments -contains $parts[1]) { $problems.Add("forbidden file in bundle: $rel") }
        } elseif ($segments -contains $bad -or $segments[-1] -like "*$bad*") {
            $problems.Add("forbidden path in bundle: $rel")
        }
    }
    if ($file.Extension -eq '.py') {
        $text = [System.IO.File]::ReadAllText($file.FullName)
        if ($text -match '(?m)^\s*(from|import)\s+(azure|long_haul\.(bridge|work)|\.+(bridge|work))\b') { $problems.Add("operator import in: $rel") }
        if ($text -match '(?m)^(from|import)\s+(tailscale|paramiko)\b') { $problems.Add("remote-access import in: $rel") }
    }
}
if ($problems.Count) { throw ("Bundle audit failed:`n  " + ($problems -join "`n  ")) }

# ---------------------------------------------------------------- manifest (no clocks, no machine names)
$entries = Get-ChildItem -LiteralPath $stage -Recurse -File |
    Sort-Object { Get-Rel $stage $_.FullName } |
    ForEach-Object {
        [ordered]@{ path = (Get-Rel $stage $_.FullName); size = $_.Length; sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $_.FullName).Hash.ToLowerInvariant() }
    }
$manifest = [ordered]@{
    schema = 1; product = 'long-haul-home'; version = $Version; source_date_epoch = $SourceDateEpoch
    excluded = @('bridge/', 'fleet', 'azure ledger access', 'tailnet', 'contribute compute', 'provider/lifecycle.py', 'pi and t3 registration')
    files = @($entries)
}
$json = ($manifest | ConvertTo-Json -Depth 6).Replace("`r`n", "`n")
[System.IO.File]::WriteAllText((Join-Path $OutDir 'bundle-manifest.json'), $json + "`n", (New-Object System.Text.UTF8Encoding($false)))
Write-Host ("Staged {0} files in {1}" -f @($entries).Count, $stage)

if ($StageOnly) { return }

# ---------------------------------------------------------------- deterministic zip
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zipPath = Join-Path $OutDir ("LongHaulHome-{0}-win-x64.zip" -f $Version)
$zip = [System.IO.Compression.ZipFile]::Open($zipPath, [System.IO.Compression.ZipArchiveMode]::Create)
try {
    foreach ($entry in $entries) {
        $item = $zip.CreateEntry(("LongHaulHome/" + $entry.path), [System.IO.Compression.CompressionLevel]::Optimal)
        $item.LastWriteTime = [DateTimeOffset]$stamp      # set before the bytes are written
        $out = $item.Open()
        try {
            $bytes = [System.IO.File]::ReadAllBytes((Join-Path $stage $entry.path))
            $out.Write($bytes, 0, $bytes.Length)
        } finally { $out.Dispose() }
    }
} finally { $zip.Dispose() }
$hash = (Get-FileHash -Algorithm SHA256 -LiteralPath $zipPath).Hash.ToLowerInvariant()
[System.IO.File]::WriteAllText("$zipPath.sha256", "$hash  $(Split-Path -Leaf $zipPath)`n", (New-Object System.Text.UTF8Encoding($false)))
Write-Host "Wrote $zipPath"
Write-Host "SHA-256 $hash"
