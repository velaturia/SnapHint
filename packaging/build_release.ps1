param(
    [string]$Version = "v1.0.0",
    [string]$PyInstallerVersion = "6.22.3",
    [string]$FfmpegReleaseTag = "latest",
    [string]$FfmpegArchiveName = "ffmpeg-master-latest-win64-gpl-shared.zip",
    [string]$FfmpegUrl = "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl-shared.zip",
    [string]$FfmpegChecksumUrl = "https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/download/latest/checksums.sha256",
    [string]$FfmpegSha256 = "",
    [string]$FfmpegCommit = "",
    [string]$OutputRoot,
    [switch]$Offline,
    [switch]$SkipFfmpegDownload,
    [switch]$SkipZip
)

$ErrorActionPreference = "Stop"

if ($Version -notmatch '^[A-Za-z0-9._-]+$') {
    throw "Invalid Version label '$Version'. Only letters, digits, '.', '_' and '-' are allowed."
}

$ProjectDir = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$BuildVenv = Join-Path $ProjectDir ".venv-build"
$BuildPython = Join-Path $BuildVenv "Scripts\python.exe"
$SpecFile = Join-Path $PSScriptRoot "SnapHint.spec"
$VendorDir = Join-Path $PSScriptRoot "vendor"
$FfmpegZip = Join-Path $VendorDir $FfmpegArchiveName
$FfmpegStageSuffix = if ($FfmpegCommit) { $FfmpegCommit } else { $FfmpegReleaseTag }
$FfmpegStage = Join-Path $VendorDir ("ffmpeg-bin-" + $FfmpegStageSuffix)
if (-not $OutputRoot) { $OutputRoot = $ProjectDir }
$OutputRoot = [System.IO.Path]::GetFullPath($OutputRoot)
$DistRoot = Join-Path $OutputRoot "dist"
$DistAppDir = Join-Path $DistRoot "轻简AI截图"
$WorkRoot = Join-Path $OutputRoot "build"
$ReleaseDir = Join-Path $OutputRoot "release"

foreach ($localConfig in @("config.json", "config.corrupt.json")) {
    if (Test-Path -LiteralPath (Join-Path $DistAppDir $localConfig)) {
        throw "The existing build contains $localConfig. Use -OutputRoot to build into a separate folder."
    }
}

function Assert-ExitCode([string]$Step) {
    if ($LASTEXITCODE -ne 0) {
        throw "$Step failed with exit code $LASTEXITCODE"
    }
}

function Assert-Sha256([string]$Path, [string]$ExpectedHash) {
    if (-not $ExpectedHash) { return }
    $Actual = (Get-FileHash -Path $Path -Algorithm SHA256).Hash.ToLowerInvariant()
    $Expected = $ExpectedHash.Trim().ToLowerInvariant()
    if ($Actual -ne $Expected) {
        throw "SHA256 mismatch for $Path`nExpected: $Expected`nActual:   $Actual"
    }
}

Write-Host "==> [1/5] Preparing isolated build venv (.venv-build, pyinstaller==$PyInstallerVersion)" -ForegroundColor Cyan
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw "uv is required to build. Install uv from https://docs.astral.sh/uv/"
}

if (-not (Test-Path $BuildPython)) {
    uv venv --python 3.12 $BuildVenv
    Assert-ExitCode "uv venv"
}

$UvInstall = @("pip", "install", "--python", $BuildPython, "-r", (Join-Path $ProjectDir "requirements.txt"), "pyinstaller==$PyInstallerVersion")
if ($Offline) { $UvInstall += "--offline" }
& uv @UvInstall
Assert-ExitCode "uv pip install"

Write-Host "==> [2/5] Pre-generating comtypes UIAutomationClient wrapper" -ForegroundColor Cyan
& $BuildPython -c "import comtypes.client as cc; cc.GetModule('UIAutomationCore.dll'); from comtypes.gen import UIAutomationClient; print('UIA wrapper ready:', UIAutomationClient.__file__)"
Assert-ExitCode "comtypes UIAutomationClient generation"

Write-Host "==> [3/5] Preparing FFmpeg ($FfmpegArchiveName)" -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path $VendorDir | Out-Null
$ResolvedFfmpegSha256 = $FfmpegSha256.Trim().ToLowerInvariant()

if (-not $Offline -and -not $SkipFfmpegDownload) {
    if (-not $ResolvedFfmpegSha256 -and $FfmpegChecksumUrl) {
        Write-Host "    Fetching FFmpeg checksum manifest $FfmpegChecksumUrl ..."
        $ChecksumLines = & curl.exe -fsSL --retry 3 --retry-delay 2 $FfmpegChecksumUrl
        Assert-ExitCode "curl ffmpeg checksums"
        $MatchedLine = $ChecksumLines | Where-Object { $_ -match ("^([0-9a-fA-F]{64})\s+\*?" + [regex]::Escape($FfmpegArchiveName) + "$") } | Select-Object -First 1
        if (-not $MatchedLine) {
            throw "Could not find SHA256 entry for '$FfmpegArchiveName' in $FfmpegChecksumUrl"
        }
        $ResolvedFfmpegSha256 = ($MatchedLine -split '\s+')[0].Trim().ToLowerInvariant()
        Write-Host "    Resolved expected FFmpeg SHA256: $ResolvedFfmpegSha256"
    }

    $NeedsExtract = -not (Test-Path (Join-Path $FfmpegStage "ffmpeg.exe"))
    $NeedDownload = -not (Test-Path $FfmpegZip)
    if (-not $NeedDownload -and $ResolvedFfmpegSha256) {
        $CachedHash = (Get-FileHash -Path $FfmpegZip -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($CachedHash -ne $ResolvedFfmpegSha256) {
            Write-Host "    Cached FFmpeg archive hash differs from latest release; re-downloading..."
            $NeedDownload = $true
            $NeedsExtract = $true
        }
    }

    if ($NeedDownload) {
        Write-Host "    Downloading $FfmpegUrl ..."
        curl.exe -fL --retry 3 --retry-delay 2 $FfmpegUrl -o $FfmpegZip
        Assert-ExitCode "curl ffmpeg"
        $NeedsExtract = $true
    }

    if ($ResolvedFfmpegSha256) {
        Assert-Sha256 -Path $FfmpegZip -ExpectedHash $ResolvedFfmpegSha256
        Write-Host "    FFmpeg archive SHA256 verified: $ResolvedFfmpegSha256" -ForegroundColor Green
    } else {
        $ResolvedFfmpegSha256 = (Get-FileHash -Path $FfmpegZip -Algorithm SHA256).Hash.ToLowerInvariant()
    }

    if ($NeedsExtract) {
        $ExtractTmp = Join-Path $VendorDir "_extract_tmp"
        if (Test-Path $ExtractTmp) { Remove-Item -Recurse -Force $ExtractTmp }
        Expand-Archive -Path $FfmpegZip -DestinationPath $ExtractTmp -Force

        $BinDir = Get-ChildItem -Path $ExtractTmp -Directory | ForEach-Object { Join-Path $_.FullName "bin" } | Where-Object { Test-Path $_ } | Select-Object -First 1
        if (-not $BinDir) {
            throw "Could not locate bin/ directory inside downloaded FFmpeg archive."
        }

        if (Test-Path $FfmpegStage) { Remove-Item -Recurse -Force $FfmpegStage }
        New-Item -ItemType Directory -Force -Path $FfmpegStage | Out-Null

        Copy-Item -Path (Join-Path $BinDir "ffmpeg.exe") -Destination $FfmpegStage -Force
        Copy-Item -Path (Join-Path $BinDir "ffprobe.exe") -Destination $FfmpegStage -Force
        Get-ChildItem -Path $BinDir -Filter "*.dll" | Copy-Item -Destination $FfmpegStage -Force
        Remove-Item -Recurse -Force $ExtractTmp
    }
} elseif (-not (Test-Path (Join-Path $FfmpegStage "ffmpeg.exe"))) {
    $FallbackStage = Get-ChildItem -Path $VendorDir -Directory -Filter "ffmpeg-bin-*" -ErrorAction SilentlyContinue |
        Where-Object { (Test-Path (Join-Path $_.FullName "ffmpeg.exe")) -and (Test-Path (Join-Path $_.FullName "ffprobe.exe")) } |
        Select-Object -First 1
    if ($FallbackStage) {
        $FfmpegStage = $FallbackStage.FullName
        Write-Host "    Using cached local FFmpeg stage: $FfmpegStage"
    }
}

$BundledFfmpegExe = Join-Path $FfmpegStage "ffmpeg.exe"
$BundledFfprobeExe = Join-Path $FfmpegStage "ffprobe.exe"
if (-not (Test-Path $BundledFfmpegExe) -or -not (Test-Path $BundledFfprobeExe)) {
    throw "Bundled ffmpeg.exe / ffprobe.exe not found in $FfmpegStage"
}

Write-Host "    Verifying bundled FFmpeg encoders & filters..."
$FfmpegVerLines = & $BundledFfmpegExe -version 2>&1
$FfmpegVerSummary = ($FfmpegVerLines | Select-Object -First 3) -join "`n"
if (-not $FfmpegCommit -and $FfmpegVerSummary -match '-g([0-9a-fA-F]{7,40})') {
    $FfmpegCommit = $Matches[1].ToLowerInvariant()
}
$Encoders = & $BundledFfmpegExe -hide_banner -encoders 2>&1 | Out-String
$Filters = & $BundledFfmpegExe -hide_banner -filters 2>&1 | Out-String
$Devices = & $BundledFfmpegExe -hide_banner -devices 2>&1 | Out-String
foreach ($req in @("libx264", "h264_nvenc", "h264_amf", "h264_qsv")) {
    if ($Encoders -notmatch $req) { throw "Bundled FFmpeg is missing encoder: $req" }
}
foreach ($req in @("ddagrab", "palettegen", "atempo")) {
    if ($Filters -notmatch $req) { throw "Bundled FFmpeg is missing filter: $req" }
}
if ($Devices -notmatch "gdigrab") { throw "Bundled FFmpeg is missing device: gdigrab" }
Write-Host "    FFmpeg capabilities verified (ddagrab, gdigrab, libx264, nvenc, amf, qsv, palettegen, atempo)." -ForegroundColor Green

Write-Host "==> [4/5] Running PyInstaller build" -ForegroundColor Cyan
Push-Location $ProjectDir
try {
    & $BuildPython -m PyInstaller --noconfirm --clean --distpath $DistRoot --workpath $WorkRoot $SpecFile
    Assert-ExitCode "PyInstaller"
} finally {
    Pop-Location
}

Write-Host "==> [5/5] Assembling portable package, licenses & privacy checks" -ForegroundColor Cyan
$TargetFfmpegDir = Join-Path $DistAppDir "ffmpeg"
New-Item -ItemType Directory -Force -Path $TargetFfmpegDir | Out-Null
Copy-Item -Path (Join-Path $FfmpegStage "*") -Destination $TargetFfmpegDir -Force

Copy-Item -Path (Join-Path $ProjectDir "LICENSE") -Destination $DistAppDir -Force
Copy-Item -Path (Join-Path $ProjectDir "LICENSE.LGPLv3") -Destination $DistAppDir -Force

$NoticesBase = Get-Content -Path (Join-Path $ProjectDir "THIRD_PARTY_NOTICES.md") -Raw -Encoding UTF8
$ProvenanceSha256 = if ($ResolvedFfmpegSha256) { $ResolvedFfmpegSha256 } else { "local-cached" }
$ProvenanceCommitLine = if ($FfmpegCommit) {
    "- **FFmpeg Upstream Commit**: https://github.com/FFmpeg/FFmpeg/commit/$FfmpegCommit"
} else {
    "- **FFmpeg Upstream Commit**: see FFmpeg Build Info below"
}
$BuildRecord = @"

---

## Bundled Build Provenance ($Version)

- **PyInstaller Version**: ``$PyInstallerVersion``
- **FFmpeg Archive**: ``$FfmpegArchiveName``
- **FFmpeg Archive SHA256**: ``$ProvenanceSha256``
- **FFmpeg Build Release**: https://github.com/FFmpeg-Builds/FFmpeg-Builds/releases/tag/$FfmpegReleaseTag
$ProvenanceCommitLine
- **FFmpeg Build Info**:
``````text
$FfmpegVerSummary
``````
"@
[System.IO.File]::WriteAllText(
    (Join-Path $DistAppDir "THIRD_PARTY_NOTICES.md"),
    ($NoticesBase.TrimEnd() + "`n" + $BuildRecord),
    [System.Text.UTF8Encoding]::new($false)
)

$QuickStart = @"
SnapHint · 轻简AI截图（便携版使用说明）
======================================

1. 直接双击「轻简AI截图.exe」启动，程序会安静驻留在右下角系统托盘。
   - 首次启动若 Windows SmartScreen 弹出安全提示，点击「更多信息」->「仍要运行」即可。
   - 默认截图快捷键：Alt+A。若组合键被占用，托盘会显示本次可用的备用键；下次启动会重新尝试首选键。

2. 开箱即用的本地功能（无需配置 AI）：
   - 截图与标注（矩形 / 箭头 / 画笔 / 马赛克 / 文字 / 保存 / 复制）
   - 实况取字（点击「文」，基于 Windows 本地 OCR 原位框选复制）
   - 区域录屏（MP4 含系统声 / 高清 GIF）与内置轻剪辑（已内置 FFmpeg，无需额外安装）

3. 启用 AI 解惑 / AI 精译 / AI 精提：
   - 普通截图、标注与本地取字在本机处理。点击谷歌翻译会发送本地识别的文字；启动 AI 功能会使用配置的识图接口。
   - 右键右下角托盘图标 ->「设置」-> 填入您的 API Base URL、API Key 与支持视觉的模型名，点击「测试连接」验证识图连通性即可。
   - API Key 会通过当前 Windows 账号 DPAPI 加密保存在同目录 config.json 中，不会明文落盘。

4. 卸载：
   - 若开启过「开机自启」，请先在托盘菜单取消勾选，再退出并直接删除整个文件夹即可。
"@
[System.IO.File]::WriteAllText((Join-Path $DistAppDir "使用说明.txt"), $QuickStart, [System.Text.UTF8Encoding]::new($true))

# Privacy gate: ensure no personal config or logs leaked into dist.
foreach ($forbidden in @("config.json", "config.corrupt.json")) {
    $leaked = Join-Path $DistAppDir $forbidden
    if (Test-Path $leaked) {
        Remove-Item -Force $leaked
        throw "Privacy check failed: unexpected $forbidden inside dist directory."
    }
}

$DirSizeMB = [math]::Round(((Get-ChildItem -Recurse -File $DistAppDir | Measure-Object -Property Length -Sum).Sum / 1MB), 1)
Write-Host "    Dist folder ready: $DistAppDir ($DirSizeMB MB uncompressed)" -ForegroundColor Green

if (-not $SkipZip) {
    New-Item -ItemType Directory -Force -Path $ReleaseDir | Out-Null
    $ZipPath = Join-Path $ReleaseDir "SnapHint-$Version-win64-portable.zip"
    if (Test-Path $ZipPath) { Remove-Item -Force $ZipPath }
    Compress-Archive -Path $DistAppDir -DestinationPath $ZipPath -CompressionLevel Optimal
    $ZipSizeMB = [math]::Round(((Get-Item $ZipPath).Length / 1MB), 1)
    Write-Host "    Portable zip created: $ZipPath ($ZipSizeMB MB)" -ForegroundColor Green
}
