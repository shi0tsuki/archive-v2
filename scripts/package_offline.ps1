# 干部人事档案智能整档 V2.0 — 最小部署包构建脚本
# 说明:
#   只构建“部署 + 启动”所需的最小交付包，不包含运行时资产（模型、llama.cpp、便携 Python、依赖）。
#   运行时资产由包内 1_一键部署与环境体检.exe 在首次部署阶段从国内镜像联网下载（约 8 GB），
#   部署完成后即可离线使用。
# 用法:
#   pwsh -File scripts\package_offline.ps1 -DryRun                          # 仅统计校验，不写入任何文件
#   pwsh -File scripts\package_offline.ps1                                  # 暂存目录 dist\干部人事档案智能整档V2.0 -> ZIP 到 dist\
#   pwsh -File scripts\package_offline.ps1 -OutputDir "D:\out" -ZipOutputDir "D:\Release"
#   pwsh -File scripts\package_offline.ps1 -OutputDir "D:\out" -KeepStaging # 仅构建暂存目录（不生成 ZIP，不清理暂存目录）

param(
    [string]$OutputDir = "",
    [string]$ZipOutputDir = "",
    [string]$TopFolderName = "干部人事档案智能整档V2.0",
    [switch]$KeepStaging,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {}

$V2Root = [System.IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot))

function Resolve-UserPath {
    param(
        [string]$PathValue,
        [string]$DefaultRelative
    )
    if (-not $PathValue) {
        $PathValue = $DefaultRelative
    }
    if (-not [System.IO.Path]::IsPathRooted($PathValue)) {
        $PathValue = Join-Path $V2Root $PathValue
    }
    return [System.IO.Path]::GetFullPath($PathValue)
}

$OutputDir = Resolve-UserPath -PathValue $OutputDir -DefaultRelative "dist"
$ZipOutputDir = Resolve-UserPath -PathValue $ZipOutputDir -DefaultRelative "dist"
$StagingDir = Join-Path $OutputDir $TopFolderName

$Utf8Bom = [System.Text.UTF8Encoding]::new($true)
$Utf8NoBom = [System.Text.UTF8Encoding]::new($false)

function Write-TextFileStrict {
    param(
        [string]$Path,
        [string]$Content,
        [System.Text.Encoding]$Encoding
    )
    $parent = Split-Path -Parent $Path
    if ($parent -and -not (Test-Path -LiteralPath $parent)) {
        New-Item -ItemType Directory -Force -Path $parent | Out-Null
    }
    $crlf = ($Content -replace "\r?\n", "`r`n")
    if (-not $crlf.EndsWith("`r`n")) {
        $crlf += "`r`n"
    }
    [System.IO.File]::WriteAllText($Path, $crlf, $Encoding)
}

function Format-SizeText {
    param([int64]$Bytes)
    if ($Bytes -ge 1MB) {
        return ("{0:N2} MB" -f ($Bytes / 1MB))
    }
    return ("{0:N1} KB" -f ($Bytes / 1KB))
}

function Resolve-ZipPython {
    $candidates = @()
    if ($env:ARCHIVE_V2_PYTHON) {
        $candidates += $env:ARCHIVE_V2_PYTHON
    }
    $candidates += (Join-Path $V2Root "runtime\.venv\Scripts\python.exe")
    foreach ($c in $candidates) {
        if ($c -and (Test-Path -LiteralPath $c)) {
            return @($c)
        }
    }
    $pyCmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($pyCmd -and $pyCmd.Source) {
        return @($pyCmd.Source)
    }
    $pyLauncher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($pyLauncher -and $pyLauncher.Source) {
        return @($pyLauncher.Source, "-3")
    }
    throw "未找到可用的 Python 解释器，无法执行 ZIP 打包（可先运行 tools\setup_env.ps1 或安装 Python 3 后重试）。"
}

# 交付包内固定文件名
$DeployExeName = "1_一键部署与环境体检.exe"
$LaunchBatName = "开始整理V2.bat"
$GuideName = "使用说明.txt"
$ManifestName = "offline_bundle_manifest.json"

$DateTag = Get-Date -Format "yyyyMMdd"
$ZipFileName = "{0}_部署包_{1}.zip" -f $TopFolderName, $DateTag
$ReportFileName = "{0}_部署包_{1}.manifest.json" -f $TopFolderName, $DateTag
$BuildOutExe = Join-Path $V2Root ".cache\build\一键部署与环境体检.exe"

# 复制 app / web 时排除的缓存与测试产物
$ExcludeDirNames = @("__pycache__", ".pytest_cache", ".cache", "rules_history")
$ExcludeFilePatterns = @("*.pyc", "*.pyo")

# 配置文件只随包分发干净三件套（config\rules_history 为空运行目录，由运行时自动创建，不随包分发）
$ConfigDir = Join-Path $V2Root "config"
$CleanConfigFiles = @("settings.yaml", "classification.schema.json", "rules_default_2018.yaml")

# 最小交付包复制计划（不含运行时资产、tools、tests、打包脚本等开发内容）
$CopyPlan = @(
    @{ Name = "app（程序源码）";                Kind = "dir";    Src = (Join-Path $V2Root "app");                       Target = "app" },
    @{ Name = "web（界面资源）";                Kind = "dir";    Src = (Join-Path $V2Root "web");                       Target = "web" },
    @{ Name = "config（配置文件）";             Kind = "config"; Src = $ConfigDir;                                      Target = "config" },
    @{ Name = "scripts\launch_web.ps1";         Kind = "file";   Src = (Join-Path $V2Root "scripts\launch_web.ps1");    Target = "scripts\launch_web.ps1" },
    @{ Name = "scripts\relocate_runtime.ps1";   Kind = "file";   Src = (Join-Path $V2Root "scripts\relocate_runtime.ps1"); Target = "scripts\relocate_runtime.ps1" },
    @{ Name = ".env.v2.ps1（环境脚本）";        Kind = "file";   Src = (Join-Path $V2Root ".env.v2.ps1");               Target = ".env.v2.ps1" },
    @{ Name = "README.md（技术说明）";          Kind = "file";   Src = (Join-Path $V2Root "README.md");                 Target = "README.md" }
)

# 必需文件校验
foreach ($cf in $CleanConfigFiles) {
    $cfPath = Join-Path $ConfigDir $cf
    if (-not (Test-Path -LiteralPath $cfPath -PathType Leaf)) {
        throw "缺少必需配置文件: $cfPath"
    }
}
foreach ($item in $CopyPlan) {
    if (-not (Test-Path -LiteralPath $item.Src)) {
        throw ("缺少必需组件: {0}（{1}）" -f $item.Name, $item.Src)
    }
}

function Get-ItemStats {
    param($Item)
    $files = @()
    if ($Item.Kind -eq "config") {
        foreach ($cf in $CleanConfigFiles) {
            $files += @(Get-Item -LiteralPath (Join-Path $Item.Src $cf))
        }
    } elseif ($Item.Kind -eq "dir") {
        $files = @(Get-ChildItem -LiteralPath $Item.Src -Recurse -File -Force -ErrorAction SilentlyContinue | Where-Object {
            $full = $_.FullName
            $badDir = $false
            foreach ($xd in $ExcludeDirNames) {
                if ($full -like ("*\{0}\*" -f $xd)) { $badDir = $true; break }
            }
            if ($badDir) { return $false }
            foreach ($pat in $ExcludeFilePatterns) {
                if ($_.Name -like $pat) { return $false }
            }
            return $true
        })
    } else {
        $files = @(Get-Item -LiteralPath $Item.Src)
    }
    $sumObj = ($files | Measure-Object -Property Length -Sum).Sum
    $bytes = if ($sumObj) { [int64]$sumObj } else { [int64]0 }
    return [PSCustomObject]@{
        Files = [int]$files.Count
        Bytes = $bytes
    }
}

$PlanStats = @()
$TotalFiles = 0
$TotalBytes = [int64]0
foreach ($item in $CopyPlan) {
    $st = Get-ItemStats -Item $item
    $TotalFiles += $st.Files
    $TotalBytes += $st.Bytes
    $PlanStats += [PSCustomObject]@{
        Component = $item.Name
        Target    = $item.Target
        Files     = $st.Files
        SizeBytes = $st.Bytes
        SizeMB    = [math]::Round($st.Bytes / 1MB, 2)
    }
}

$ModeText = "构建暂存目录并生成 ZIP -> {0}" -f $ZipOutputDir
if ($DryRun) {
    $ModeText = "DRY-RUN（仅统计校验，不写入任何文件）"
} elseif ($KeepStaging) {
    $ModeText = "仅构建暂存目录（不生成 ZIP，保留暂存目录）"
}

Write-Host "========================================================" -ForegroundColor Cyan
Write-Host "  干部人事档案智能整档 V2.0 — 最小部署包构建" -ForegroundColor Cyan
Write-Host "========================================================" -ForegroundColor Cyan
Write-Host ("  仓库根目录  : {0}" -f $V2Root)
Write-Host ("  暂存目录    : {0}" -f $StagingDir)
Write-Host ("  ZIP 输出目录: {0}" -f $ZipOutputDir)
Write-Host ("  运行模式    : {0}" -f $ModeText)
Write-Host ""

Write-Host "[组件清单]" -ForegroundColor Cyan
foreach ($st in $PlanStats) {
    Write-Host ("  [文件] {0,-30} | {1,5} 文件 | {2,12} | {3}" -f $st.Component, $st.Files, (Format-SizeText $st.SizeBytes), $st.Target)
}
Write-Host ("  [部署] {0,-30} | 将构建部署 EXE（由 scripts\build_deploy_exe.ps1 生成，约 30 MB）" -f $DeployExeName)
Write-Host ("  [生成] {0}" -f $LaunchBatName)
Write-Host ("  [生成] {0}（非程序员操作说明）" -f $GuideName)
Write-Host ("  [生成] {0}（打包清单）" -f $ManifestName)
Write-Host "--------------------------------------------------------"
Write-Host ("  合计源文件: {0} 文件 | {1}" -f $TotalFiles, (Format-SizeText $TotalBytes)) -ForegroundColor Green
Write-Host "  运行时资产（模型、推理引擎、便携 Python、运行依赖）不随包分发：" -ForegroundColor DarkGray
Write-Host "  首次部署时由部署程序从国内镜像（ModelScope 魔搭 / hf-mirror / gh-proxy / 清华 PyPI）联网下载，约 8 GB。" -ForegroundColor DarkGray
Write-Host ""

if ($DryRun) {
    Write-Host ("  ZIP 成品文件名（正式构建时生成）: {0}" -f $ZipFileName) -ForegroundColor DarkGray
    Write-Host ""
    Write-Host "DRY-RUN 校验通过：未构建部署 EXE，未复制任何文件，未写入 ZIP。" -ForegroundColor Green
    exit 0
}

# 确保输出目录存在
foreach ($d in @($OutputDir, $ZipOutputDir)) {
    if (-not (Test-Path -LiteralPath $d)) {
        New-Item -ItemType Directory -Force -Path $d | Out-Null
    }
}

# ---------- 第 1 步：准备暂存目录 ----------
Write-Host "[1/5] 准备暂存目录..." -ForegroundColor Cyan
if (Test-Path -LiteralPath $StagingDir) {
    Write-Host ("  -> 清理旧暂存目录: {0}" -f $StagingDir) -ForegroundColor DarkGray
    Remove-Item -LiteralPath $StagingDir -Recurse -Force
}
New-Item -ItemType Directory -Force -Path $StagingDir | Out-Null

# ---------- 第 2 步：复制最小交付包文件 ----------
Write-Host ""
Write-Host "[2/5] 正在复制最小交付包文件..." -ForegroundColor Cyan
foreach ($item in $CopyPlan) {
    $dst = Join-Path $StagingDir $item.Target
    if ($item.Kind -eq "config") {
        if (-not (Test-Path -LiteralPath $dst)) {
            New-Item -ItemType Directory -Force -Path $dst | Out-Null
        }
        foreach ($cf in $CleanConfigFiles) {
            Copy-Item -LiteralPath (Join-Path $item.Src $cf) -Destination (Join-Path $dst $cf) -Force
        }
    } elseif ($item.Kind -eq "dir") {
        if (-not (Test-Path -LiteralPath $dst)) {
            New-Item -ItemType Directory -Force -Path $dst | Out-Null
        }
        & robocopy $item.Src $dst /E /COPY:DAT /R:1 /W:1 /NP /NFL /NDL /XD $ExcludeDirNames /XF $ExcludeFilePatterns | Out-Null
        if ($LASTEXITCODE -ge 8) {
            throw ("robocopy 复制失败（{0}），退出码: {1}" -f $item.Name, $LASTEXITCODE)
        }
    } else {
        $parent = Split-Path -Parent $dst
        if ($parent -and -not (Test-Path -LiteralPath $parent)) {
            New-Item -ItemType Directory -Force -Path $parent | Out-Null
        }
        Copy-Item -LiteralPath $item.Src -Destination $dst -Force
    }
    Write-Host ("  -> 已复制 {0}" -f $item.Name) -ForegroundColor DarkGreen
}

# ---------- 第 3 步：构建部署程序 EXE ----------
Write-Host ""
Write-Host "[3/5] 正在构建部署程序 EXE..." -ForegroundColor Cyan
$BuildScript = Join-Path $V2Root "scripts\build_deploy_exe.ps1"
if (-not (Test-Path -LiteralPath $BuildScript)) {
    throw "缺少部署程序构建脚本: $BuildScript"
}
& $BuildScript -OutputPath $BuildOutExe
if (-not (Test-Path -LiteralPath $BuildOutExe)) {
    throw ("部署程序构建失败：未找到输出文件 {0}" -f $BuildOutExe)
}
$DeployExeDst = Join-Path $StagingDir $DeployExeName
Copy-Item -LiteralPath $BuildOutExe -Destination $DeployExeDst -Force
$exeInfo = Get-Item -LiteralPath $DeployExeDst
Write-Host ("  -> 已生成 {0}（{1}）" -f $DeployExeName, (Format-SizeText $exeInfo.Length)) -ForegroundColor DarkGreen

# ---------- 第 4 步：生成启动脚本、使用说明与打包清单 ----------
Write-Host ""
Write-Host "[4/5] 正在生成启动脚本、使用说明与打包清单..." -ForegroundColor Cyan

# 生成 开始整理V2.bat（UTF-8 无 BOM + CRLF，内容为纯 ASCII）
$LaunchBat = @'
@echo off
chcp 65001>nul
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\launch_web.ps1"
'@
Write-TextFileStrict -Path (Join-Path $StagingDir $LaunchBatName) -Content $LaunchBat -Encoding $Utf8NoBom

# 生成 使用说明.txt（UTF-8 with BOM + CRLF，面向非程序员）
$UserGuide = @'
============================================================
  干部人事档案智能整档 V2.0 — 使用说明
============================================================

本软件为绿色便携版，解压即可使用，不会修改您的原始档案扫描图片。
首次部署需要联网下载运行组件（约 8 GB，全部使用国内镜像，无需代理），
部署完成后即可完全离线使用。

------------------------------------------------------------
一、四步快速上手
------------------------------------------------------------

第 1 步：解压到非系统盘（推荐 D 盘或 E 盘）
  右键点击收到的 .zip 压缩包，选择“全部解压缩”或“解压到当前文件夹”。
  建议解压路径示例：D:\干部人事档案智能整档V2.0\
  （请勿在压缩包里直接双击运行，请先完整解压。）

第 2 步：双击“1_一键部署与环境体检.exe”
  进入解压后的文件夹，双击运行：
      1_一键部署与环境体检.exe
  程序会先自动进行环境自检（显卡与驱动、磁盘空间、网络连通性等）。
  若提示某项不满足，请按窗口中的中文提示处理后重新运行。

第 3 步：环境自检通过后，点击“开始部署”
  程序会自动从国内镜像（ModelScope 魔搭 / hf-mirror / gh-proxy /
  清华 PyPI，无需代理）联网下载约 8 GB 的运行组件，包括：
    - 推理引擎 llama.cpp
    - 便携 Python 与运行依赖
    - OCR、向量、重排与语言模型
  下载过程会在窗口内显示进度与日志，请耐心等待，不要关闭窗口。
  下载完成后程序会自动安装并完成环境校验，并自动清理临时下载文件。
  【暂停/终止】部署中可点击“暂停部署”停止下载（按钮变为“继续部署”
  可恢复）；点击“终止部署”或直接关闭窗口会立即停止后台下载进程，
  并自动清理已下载的临时文件，不会在后台继续下载。

第 4 步：启动软件
  部署完成后点击窗口中的“启动软件”，或直接双击文件夹内的
  “开始整理V2.bat”，浏览器会自动打开操作界面。
  【提示】使用时请保持弹出的黑色窗口开启，关闭黑窗即停止服务。

------------------------------------------------------------
二、电脑配置要求
------------------------------------------------------------
- 操作系统：Windows 10 / 11（64 位）
- 显卡：NVIDIA 独立显卡及驱动（建议显存 8 GB 及以上）
- 磁盘：建议预留 15 GB 以上空闲空间（如长期保存大量档案，建议 30 GB 以上）
- 网络：首次部署需要联网；部署完成后可离线使用

------------------------------------------------------------
三、常见问题
------------------------------------------------------------
问题 1：环境自检提示未检测到 NVIDIA 显卡或驱动异常
  解决：安装或更新 NVIDIA 显卡驱动（需支持 CUDA 12），重启电脑后
        重新双击“1_一键部署与环境体检.exe”。

问题 2：下载中断或网络不稳定
  解决：重新双击“1_一键部署与环境体检.exe”，再次点击“开始部署”，
        程序会自动续传未下载完的文件，并跳过已完成的项。
        （注意：点击“终止部署”或关闭窗口会清理临时文件，需重新开始下载。）

问题 2-1：如何暂停或停止部署
  解决：点击“暂停部署”可暂停下载并保留进度，按钮变为“继续部署”后
        可恢复；点击“终止部署”或关闭窗口将立即停止后台下载进程并
        清理临时下载文件。

问题 3：提示磁盘空间不足
  解决：清理磁盘，或改到空间充足的盘符解压（建议 D / E 盘，预留 15 GB 以上）。

问题 4：移动了整个文件夹，或换到另一台电脑运行
  解决：在新位置重新双击“1_一键部署与环境体检.exe”并点击“开始部署”，
        程序会自动修正运行路径并校验已下载的组件。

问题 5：部署过程中出现问题需要排查
  解决：部署日志保存在 runtime\deploy.log，可连同日志内容一并反馈。

------------------------------------------------------------
四、数据安全
------------------------------------------------------------
- 您导入的原始扫描图片始终保持只读，绝不重命名、旋转、移动或删除；
- 导出结果默认保存在软件目录的 workspaces\ 下，也可在界面中自定义到其他文件夹；
- 如需查看技术说明，请参阅同目录 README.md。
'@
Write-TextFileStrict -Path (Join-Path $StagingDir $GuideName) -Content $UserGuide -Encoding $Utf8Bom

# 兜底清理：暂存根目录下不允许出现运行数据目录、开发目录或缓存目录（由运行时自动创建）
foreach ($fd in @("workspaces", "exports", "logs", "data", "tests", "tests_ui", ".cache", "tools")) {
    $fp = Join-Path $StagingDir $fd
    if (Test-Path -LiteralPath $fp) {
        Remove-Item -LiteralPath $fp -Recurse -Force
    }
}

# 统计暂存目录实际文件总量（不写入本地绝对路径）
$FinalFiles = @(Get-ChildItem -LiteralPath $StagingDir -Recurse -File -Force)
$FinalTotalFiles = $FinalFiles.Count
$FinalTotalBytes = [int64](($FinalFiles | Measure-Object -Property Length -Sum).Sum)

$LaunchBatInfo = Get-Item -LiteralPath (Join-Path $StagingDir $LaunchBatName)
$GuideInfo = Get-Item -LiteralPath (Join-Path $StagingDir $GuideName)

$Components = @()
foreach ($st in $PlanStats) {
    $Components += [ordered]@{
        component = $st.Target
        files     = $st.Files
        size_mb   = $st.SizeMB
    }
}
$Components += [ordered]@{
    component = $DeployExeName
    files     = 1
    size_mb   = [math]::Round($exeInfo.Length / 1MB, 2)
}
$Components += [ordered]@{
    component = $LaunchBatName
    files     = 1
    size_mb   = [math]::Round($LaunchBatInfo.Length / 1MB, 3)
}
$Components += [ordered]@{
    component = $GuideName
    files     = 1
    size_mb   = [math]::Round($GuideInfo.Length / 1MB, 3)
}

$ZipNameForManifest = ""
if (-not $KeepStaging) {
    $ZipNameForManifest = $ZipFileName
}

$ManifestObj = [ordered]@{
    product             = $TopFolderName
    version             = "2.0.0"
    package_type        = "minimal_deploy_bundle"
    built_at            = (Get-Date -Format "o")
    top_folder          = $TopFolderName
    zip_filename        = $ZipNameForManifest
    deploy_exe          = $DeployExeName
    runtime_included    = $false
    runtime_download_gb = 8
    runtime_note        = "运行时资产（模型、llama.cpp、便携 Python、依赖）不随包分发；首次部署由 1_一键部署与环境体检.exe 从国内镜像（ModelScope 魔搭 / hf-mirror / gh-proxy / 清华 PyPI，无需代理）联网下载约 8 GB，部署完成后可离线使用。"
    generated_files     = @($LaunchBatName, $GuideName, $ManifestName)
    total_files         = $FinalTotalFiles
    total_bytes         = $FinalTotalBytes
    total_mb            = [math]::Round($FinalTotalBytes / 1MB, 2)
    components          = $Components
    excluded            = @("runtime", "tools", "tests", "tests_ui", "workspaces", "exports", "logs", "data", ".cache", "__pycache__", ".pytest_cache", "rules_history")
}
$ManifestJson = $ManifestObj | ConvertTo-Json -Depth 6
Write-TextFileStrict -Path (Join-Path $StagingDir $ManifestName) -Content $ManifestJson -Encoding $Utf8NoBom

Write-Host ("  -> 已生成 {0}、{1}、{2}" -f $LaunchBatName, $GuideName, $ManifestName) -ForegroundColor DarkGreen

# ---------- 第 5 步：生成 ZIP 部署包（-KeepStaging 时仅保留暂存目录） ----------
Write-Host ""
if ($KeepStaging) {
    Write-Host "[5/5] 已指定 -KeepStaging：保留暂存目录，不生成 ZIP。" -ForegroundColor Yellow
    Write-Host ""
    Write-Host "========================================================" -ForegroundColor Green
    Write-Host "  最小部署包目录构建完成（未生成 ZIP）" -ForegroundColor Green
    Write-Host ("  目录位置: {0}" -f $StagingDir) -ForegroundColor Green
    Write-Host "========================================================" -ForegroundColor Green
    exit 0
}

Write-Host "[5/5] 正在生成 ZIP 部署包..." -ForegroundColor Cyan
$ZipScript = Join-Path $V2Root "scripts\zip_bundle.py"
if (-not (Test-Path -LiteralPath $ZipScript)) {
    throw "缺少 ZIP 打包引擎: $ZipScript"
}
$PyCmdLine = @(Resolve-ZipPython)
$PyExe = $PyCmdLine[0]
$PyPrefix = @()
if ($PyCmdLine.Count -gt 1) {
    $PyPrefix = $PyCmdLine[1..($PyCmdLine.Count - 1)]
}
if (-not (Test-Path -LiteralPath $ZipOutputDir)) {
    New-Item -ItemType Directory -Force -Path $ZipOutputDir | Out-Null
}
$ZipPath = Join-Path $ZipOutputDir $ZipFileName
$ReportPath = Join-Path $ZipOutputDir $ReportFileName

$env:PYTHONUTF8 = "1"
& $PyExe @PyPrefix $ZipScript --staging $StagingDir --output $ZipPath --top-folder $TopFolderName --report $ReportPath
if ($LASTEXITCODE -ne 0) {
    throw ("zip_bundle.py 打包失败，退出码: {0}" -f $LASTEXITCODE)
}
if (-not (Test-Path -LiteralPath $ZipPath)) {
    throw ("ZIP 打包未生成目标文件: {0}" -f $ZipPath)
}

# 清理暂存目录
if (Test-Path -LiteralPath $StagingDir) {
    Remove-Item -LiteralPath $StagingDir -Recurse -Force
    Write-Host ("  -> 已清理暂存目录: {0}" -f $StagingDir) -ForegroundColor DarkGray
}

Write-Host ""
Write-Host "========================================================" -ForegroundColor Green
Write-Host "  最小部署包 ZIP 构建成功！" -ForegroundColor Green
Write-Host ("  成品文件: {0}" -f $ZipPath) -ForegroundColor Green
Write-Host ("  校验报告: {0}" -f $ReportPath) -ForegroundColor DarkGreen
Write-Host "========================================================" -ForegroundColor Green
