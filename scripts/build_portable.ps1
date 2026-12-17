[CmdletBinding()]
param(
    [switch]$SkipInstall,
    [string]$DistRoot = "",
    # Opt in only after preparing the bundled binary's license and source materials.
    [switch]$BundleYtDlp
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest
$repoRoot = Split-Path -Parent $PSScriptRoot
$backend = Join-Path $repoRoot "backend"
$frontend = Join-Path $repoRoot "frontend"
$python = Join-Path $backend ".venv\Scripts\python.exe"
$pyinstaller = Join-Path $backend ".venv\Scripts\pyinstaller.exe"
$distRoot = if ([string]::IsNullOrWhiteSpace($DistRoot)) {
    Join-Path $repoRoot "dist"
}
elseif ([IO.Path]::IsPathRooted($DistRoot)) {
    [IO.Path]::GetFullPath($DistRoot)
}
else {
    [IO.Path]::GetFullPath((Join-Path $repoRoot $DistRoot))
}
$portable = Join-Path $distRoot "Video2Doc-Portable"
$pyinstallerOutput = Join-Path $distRoot "Video2Doc"
$work = Join-Path $repoRoot "build\pyinstaller"
$license = Join-Path $repoRoot "LICENSE"
$thirdPartyNotices = Join-Path $repoRoot "THIRD_PARTY_NOTICES.md"
$thirdPartyLicenses = Join-Path $repoRoot "third_party_licenses"
foreach ($requiredFile in @($license, $thirdPartyNotices)) {
    if (-not (Test-Path -LiteralPath $requiredFile -PathType Leaf)) {
        throw "Required release license material is missing: $requiredFile"
    }
}
if (-not (Test-Path -LiteralPath $thirdPartyLicenses -PathType Container)) {
    throw "Required third-party license directory is missing: $thirdPartyLicenses"
}
$downloaderArgs = @()
if ($BundleYtDlp) {
    $downloader = Join-Path $repoRoot "tools\media\yt-dlp.exe"
    if (-not (Test-Path -LiteralPath $downloader -PathType Leaf)) {
        throw "Bundled yt-dlp is missing. Run scripts\update_media_tools.ps1 first."
    }
    Write-Warning "Bundling yt-dlp requires its applicable license and corresponding source materials. This switch does not prepare or verify those materials."
    $downloaderArgs = @("--add-data", "$downloader$([IO.Path]::PathSeparator)tools")
}

if (-not (Test-Path -LiteralPath $python)) {
    throw "Backend virtual environment is missing. Run scripts\setup.ps1 first."
}
if (-not $SkipInstall) {
    Push-Location $backend
    try {
        & $python -m pip install -e ".[dev]"
        if ($LASTEXITCODE -ne 0) { throw "Backend dependency installation failed." }
    }
    finally { Pop-Location }
}
else {
    Push-Location $backend
    try {
        & $python -m pip install --no-build-isolation --no-deps -e "."
        if ($LASTEXITCODE -ne 0) { throw "Backend package metadata refresh failed." }
    }
    finally { Pop-Location }
}
if (-not (Test-Path -LiteralPath $pyinstaller)) {
    throw "PyInstaller is missing from the backend virtual environment."
}

Push-Location $frontend
try {
    $tsc = Join-Path $frontend "node_modules\.bin\tsc.cmd"
    $vite = Join-Path $frontend "node_modules\.bin\vite.cmd"
    if ((Test-Path -LiteralPath $tsc) -and (Test-Path -LiteralPath $vite)) {
        & $tsc --noEmit
        if ($LASTEXITCODE -ne 0) { throw "Frontend typecheck failed." }
        & $vite build
        if ($LASTEXITCODE -ne 0) { throw "Frontend production build failed." }
    }
    else {
        pnpm build
        if ($LASTEXITCODE -ne 0) { throw "Frontend production build failed." }
    }
}
finally { Pop-Location }

if (Test-Path -LiteralPath $portable) {
    $resolvedDist = (Resolve-Path -LiteralPath $distRoot).Path
    $resolvedPortable = (Resolve-Path -LiteralPath $portable).Path
    if (-not $resolvedPortable.StartsWith($resolvedDist + "\", [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to replace a portable directory outside dist."
    }
    Remove-Item -LiteralPath $resolvedPortable -Recurse -Force
}
if (Test-Path -LiteralPath $pyinstallerOutput) {
    $resolvedDist = (Resolve-Path -LiteralPath $distRoot).Path
    $resolvedOutput = (Resolve-Path -LiteralPath $pyinstallerOutput).Path
    if (-not $resolvedOutput.StartsWith($resolvedDist + "\", [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to replace a PyInstaller directory outside dist."
    }
    Remove-Item -LiteralPath $resolvedOutput -Recurse -Force
}

New-Item -ItemType Directory -Path $distRoot -Force | Out-Null
New-Item -ItemType Directory -Path $work -Force | Out-Null
$separator = [IO.Path]::PathSeparator
$runtimeResourceArgs = @()
# Some Python distributions extend ssl.py with an adjacent certificate policy
# file. Keep that policy intact when ssl.py is relocated into the frozen app.
$sslPolicy = [string](& $python -c 'from pathlib import Path; import ssl; p = Path(ssl.__file__).with_name("codex-rejected-cas.pem"); print(str(p) if p.is_file() else "")')
if ($LASTEXITCODE -ne 0) { throw 'Could not inspect Python SSL runtime resources.' }
$sslPolicy = $sslPolicy.Trim()
if (-not [string]::IsNullOrWhiteSpace($sslPolicy)) {
    $runtimeResourceArgs = @('--add-data', "$sslPolicy${separator}.")
}
$addFrontend = "$frontend\dist${separator}frontend_dist"
$appIcon = Join-Path $frontend 'public\video2doc.ico'
& $python (Join-Path $repoRoot 'scripts\create_app_icon.py')
if ($LASTEXITCODE -ne 0) { throw 'Application icon generation failed.' }
$addMigrations = "$backend\migrations${separator}migrations"
$addAlembic = "$backend\alembic.ini${separator}."
$addModelRuntime = "$repoRoot\scripts\model_runtime${separator}model_runtime"
$addPrompts = "$backend\app\prompts${separator}app\prompts"

Push-Location $repoRoot
try {
    & $pyinstaller `
        --noconfirm `
        --clean `
        --onedir `
        --windowed `
        --name Video2Doc `
        --icon $appIcon `
        --distpath $distRoot `
        --workpath $work `
        --specpath $work `
        --paths $backend `
        --paths "$repoRoot\tools\subtitle_cleaner" `
        --exclude-module tkinter `
        --add-data $addFrontend `
        --add-data $addMigrations `
        --add-data $addAlembic `
        --add-data $addModelRuntime `
        --add-data $addPrompts `
        @runtimeResourceArgs `
        @downloaderArgs `
        --hidden-import uvicorn.logging `
        --hidden-import uvicorn.loops.auto `
        --hidden-import uvicorn.protocols.http.auto `
        --hidden-import uvicorn.protocols.websockets.auto `
        --hidden-import uvicorn.lifespan.on `
        --hidden-import python_multipart `
        (Join-Path $backend "video2doc_launcher.py")
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed." }
}
finally { Pop-Location }

if (-not (Test-Path -LiteralPath $pyinstallerOutput)) {
    throw "PyInstaller did not create the expected Video2Doc directory."
}
$resolvedDist = (Resolve-Path -LiteralPath $distRoot).Path
$resolvedOutput = (Resolve-Path -LiteralPath $pyinstallerOutput).Path
$absolutePortable = [IO.Path]::GetFullPath($portable)
if (-not $resolvedOutput.StartsWith($resolvedDist + "\", [System.StringComparison]::OrdinalIgnoreCase) -or
    -not $absolutePortable.StartsWith($resolvedDist + "\", [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "Refusing to move a portable build outside its distribution directory."
}
Move-Item -LiteralPath $resolvedOutput -Destination $absolutePortable

# Data directories must contain source resources, not stale local bytecode caches.
foreach ($resource in @("_internal\migrations", "_internal\model_runtime")) {
    $resourceRoot = Join-Path $absolutePortable $resource
    $caches = @(Get-ChildItem -LiteralPath $resourceRoot -Directory -Recurse -Filter "__pycache__")
    foreach ($cache in $caches) {
        $resolvedCache = (Resolve-Path -LiteralPath $cache.FullName).Path
        if (-not $resolvedCache.StartsWith($absolutePortable + "\", [System.StringComparison]::OrdinalIgnoreCase)) {
            throw "Refusing to remove a bytecode cache outside the generated package."
        }
        Remove-Item -LiteralPath $resolvedCache -Recurse -Force
    }
}

$packagedPrompt = Join-Path $portable "_internal\app\prompts\faithful_article_v1.txt"
if (-not (Test-Path -LiteralPath $packagedPrompt -PathType Leaf)) {
    throw "Portable package is missing the faithful text-edit prompt."
}
Copy-Item -LiteralPath $license -Destination $portable
Copy-Item -LiteralPath $thirdPartyNotices -Destination $portable
Copy-Item -LiteralPath $thirdPartyLicenses -Destination $portable -Recurse

& $python (Join-Path $repoRoot 'scripts\build_subtitle_cleaner.py') --portable $absolutePortable --work (Join-Path $work 'subtitle-cleaner')
if ($LASTEXITCODE -ne 0) { throw "Subtitle cleaner build or smoke test failed." }

$downloaderReadme = if ($BundleYtDlp) {
    "yt-dlp is bundled. Its separate license and source requirements apply; the build switch does not prepare or verify the required materials."
}
else {
    "yt-dlp is not bundled. Install it from https://github.com/yt-dlp/yt-dlp/releases and add it to PATH or set its executable path in application settings."
}

$readme = @"
Video2Doc Portable
==================

1. Double-click Video2Doc.exe.
2. A standalone Video2Doc window opens automatically.
3. Close that window with X to stop the Video2Doc backend started by it.
4. Starting Video2Doc again while it is running does not open another window.
5. Open the local subtitle cleaner from the sidebar or run SubtitleCleaner\SubtitleCleaner.exe.
   TXT, SRT and VTT cleanup works offline without a model or media tools.
6. To keep timed subtitles and save an additional cleaned TXT, enable
   subtitle cleanup in the subtitle export options when creating a task.

Application data:
  %LOCALAPPDATA%\Video2Doc

Startup log:
  %LOCALAPPDATA%\Video2Doc\logs\launcher.log

External requirements for real tasks:
  FFmpeg, ffprobe, and the selected ASR/OCR Gateway.
  $downloaderReadme

License materials:
  LICENSE, THIRD_PARTY_NOTICES.md, third_party_licenses/ and the notices in SubtitleCleaner/.

The application never stops independently managed Docker OCR containers.
"@
Set-Content -LiteralPath (Join-Path $portable "PORTABLE_README.txt") -Value $readme -Encoding UTF8

$checkHome = Join-Path $work ("portable-check-" + [Guid]::NewGuid().ToString('N'))
$checkProcess = Start-Process -FilePath (Join-Path $portable 'Video2Doc.exe') `
    -ArgumentList @('--check-only', '--no-browser', '--app-home', ('"' + $checkHome + '"')) `
    -WorkingDirectory $portable -WindowStyle Hidden -PassThru
if (-not $checkProcess.WaitForExit(30000)) {
    $checkProcess.Kill()
    throw 'Portable runtime check timed out. The archive was not created.'
}
if ($checkProcess.ExitCode -ne 0) {
    $checkLog = Join-Path $checkHome 'logs\launcher.log'
    if (Test-Path -LiteralPath $checkLog) { Get-Content -LiteralPath $checkLog -Tail 25 }
    throw 'Portable runtime check failed. The archive was not created.'
}
Write-Host '[OK] Portable database, frontend resources, and HTTP/TLS transport initialization.'

$archive = Join-Path $distRoot "Video2Doc-Portable.zip"
if (Test-Path -LiteralPath $archive) { Remove-Item -LiteralPath $archive -Force }
Compress-Archive -LiteralPath $portable -DestinationPath $archive -CompressionLevel Optimal
Write-Host "Portable directory: $portable"
Write-Host "Portable archive: $archive"
