# 干部人事档案智能整档 V2.0 — 部署向导 EXE 构建脚本（uv + PyInstaller）
# 用途：
#   把 tools\deploy_wizard\app.py 构建为单文件、无控制台窗口的 Windows EXE，
#   供 scripts\package_offline.ps1 放入最小交付包（暂存根目录 1_一键部署与环境体检.exe）。
# 说明：
#   - 所有中间产物（构建虚拟环境、PyInstaller 输出、日志）均位于仓库 .cache\ 下（已 gitignore），不入库；
#   - 默认复用已有的输出文件（比全部源文件更新时直接跳过）；加 -Force 强制重新创建构建环境并重新构建。
# 用法：
#   pwsh -File scripts\build_deploy_exe.ps1
#   pwsh -File scripts\build_deploy_exe.ps1 -OutputPath "D:\out\1_一键部署与环境体检.exe" -Force

param(
    [string]$OutputPath = "",
    [switch]$Force
)

$ErrorActionPreference = "Stop"

try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {}

$V2Root = [System.IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot))

if (-not $OutputPath) {
    $OutputPath = Join-Path $V2Root ".cache\build\一键部署与环境体检.exe"
} elseif (-not [System.IO.Path]::IsPathRooted($OutputPath)) {
    $OutputPath = Join-Path $V2Root $OutputPath
}
$OutputPath = [System.IO.Path]::GetFullPath($OutputPath)

$CacheRoot  = Join-Path $V2Root ".cache"
$BuildRoot  = Join-Path $CacheRoot "build"
$VenvRoot   = Join-Path $CacheRoot "build_venv"
$VenvPython = Join-Path $VenvRoot "Scripts\python.exe"
$DistDir    = Join-Path $BuildRoot "dist"
$WorkDir    = Join-Path $BuildRoot "work"
$SpecDir    = $BuildRoot
$BuiltExe   = Join-Path $DistDir "deploy_wizard.exe"

$AppDir   = Join-Path $V2Root "tools\deploy_wizard"
$AppEntry = Join-Path $AppDir "app.py"
$ReqFile  = Join-Path $V2Root "requirements.txt"

# 下载清单：优先 tools\deploy_wizard\model_sources.json，兼容放在 tools\model_sources.json 的情况
$ModelSources = Join-Path $AppDir "model_sources.json"
if (-not (Test-Path -LiteralPath $ModelSources)) {
    $AltSources = Join-Path $V2Root "tools\model_sources.json"
    if (Test-Path -LiteralPath $AltSources) {
        $ModelSources = $AltSources
    }
}

function Write-BuildLogTail {
    param(
        [string]$LogPath,
        [int]$Lines = 40
    )
    if (Test-Path -LiteralPath $LogPath) {
        Write-Host ("---------- 构建日志尾部: {0} ----------" -f $LogPath) -ForegroundColor DarkYellow
        Get-Content -LiteralPath $LogPath -Tail $Lines -Encoding UTF8 | ForEach-Object { Write-Host $_ }
        Write-Host "------------------------------------------------" -ForegroundColor DarkYellow
    }
}

function Resolve-UvExe {
    $cmd = Get-Command uv.exe -ErrorAction SilentlyContinue
    if (-not $cmd) {
        $cmd = Get-Command uv -ErrorAction SilentlyContinue
    }
    if ($cmd -and $cmd.Source -and (Test-Path -LiteralPath $cmd.Source)) {
        return $cmd.Source
    }
    if ($HOME) {
        $homeUv = Join-Path $HOME ".local\bin\uv.exe"
        if (Test-Path -LiteralPath $homeUv) {
            return $homeUv
        }
    }
    if ($env:USERPROFILE) {
        $profileUv = Join-Path $env:USERPROFILE ".local\bin\uv.exe"
        if (Test-Path -LiteralPath $profileUv) {
            return $profileUv
        }
    }
    throw "未找到 uv.exe：请先安装 uv（并确保 uv 在 PATH 中，或位于 %USERPROFILE%\.local\bin\uv.exe）。"
}

Write-Host "========================================================" -ForegroundColor Cyan
Write-Host "  干部人事档案智能整档 V2.0 — 部署向导 EXE 构建" -ForegroundColor Cyan
Write-Host "========================================================" -ForegroundColor Cyan
Write-Host ("  仓库根目录  : {0}" -f $V2Root)
Write-Host ("  输出文件    : {0}" -f $OutputPath)
Write-Host ""

# 1. 校验源码与资源文件是否就绪
$Missing = @()
foreach ($req in @($AppEntry, $ModelSources, $ReqFile)) {
    if (-not (Test-Path -LiteralPath $req)) {
        $Missing += $req
    }
}
if ($Missing.Count -gt 0) {
    throw ("缺少构建部署程序所需的文件: {0}" -f ($Missing -join "; "))
}

# 2. 复用判断：输出文件已存在且比所有源文件更新时直接跳过（-Force 强制重建）
if (-not $Force -and (Test-Path -LiteralPath $OutputPath)) {
    $outTime = (Get-Item -LiteralPath $OutputPath).LastWriteTimeUtc
    $deps = @()
    $deps += @(Get-ChildItem -LiteralPath $AppDir -Recurse -File -Force -ErrorAction SilentlyContinue | Where-Object {
        $_.Extension -in @(".py", ".json")
    })
    $deps += @(Get-Item -LiteralPath $ModelSources)
    $deps += @(Get-Item -LiteralPath $ReqFile)
    $newest = $deps | Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 1
    if ($newest -and ($newest.LastWriteTimeUtc -le $outTime)) {
        Write-Host ("[跳过] 部署程序已是最新，直接复用: {0}（如需强制重建请加 -Force）" -f $OutputPath) -ForegroundColor DarkGreen
        return
    }
}

# 3. 定位 uv.exe
$UvExe = Resolve-UvExe
Write-Host ("  uv 路径     : {0}" -f $UvExe) -ForegroundColor DarkGray

# 所有 uv 缓存统一落在仓库 .cache 下，避免污染用户目录
if (-not (Test-Path -LiteralPath $CacheRoot)) {
    New-Item -ItemType Directory -Force -Path $CacheRoot | Out-Null
}
$env:UV_CACHE_DIR = Join-Path $CacheRoot "uv"
$env:PYTHONUTF8 = "1"

if (-not (Test-Path -LiteralPath $BuildRoot)) {
    New-Item -ItemType Directory -Force -Path $BuildRoot | Out-Null
}

# 4. 准备构建虚拟环境 .cache\build_venv
if ($Force -and (Test-Path -LiteralPath $VenvRoot)) {
    Write-Host "[准备] 已指定 -Force：清理并重建构建虚拟环境..." -ForegroundColor Cyan
    Remove-Item -LiteralPath $VenvRoot -Recurse -Force
}

if (-not (Test-Path -LiteralPath $VenvPython)) {
    if (Test-Path -LiteralPath $VenvRoot) {
        Remove-Item -LiteralPath $VenvRoot -Recurse -Force
    }
    Write-Host ("[准备] 创建构建虚拟环境: {0}" -f $VenvRoot) -ForegroundColor Cyan
    $prevEap = $ErrorActionPreference
    Push-Location -LiteralPath $V2Root
    try {
        $ErrorActionPreference = "Continue"
        & $UvExe venv $VenvRoot
        $venvRc = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prevEap
        Pop-Location
    }
    if ($venvRc -ne 0 -or -not (Test-Path -LiteralPath $VenvPython)) {
        throw ("uv venv 创建构建虚拟环境失败（退出码: {0}）" -f $venvRc)
    }
} else {
    Write-Host ("[准备] 复用已有构建虚拟环境: {0}" -f $VenvRoot) -ForegroundColor DarkGreen
}

# 5. 安装 PyInstaller（幂等：已安装时 uv 会快速跳过）
Write-Host "[准备] 检查并安装 PyInstaller ..." -ForegroundColor Cyan
$InstallLog = Join-Path $BuildRoot "install_pyinstaller.log"
$prevEap = $ErrorActionPreference
Push-Location -LiteralPath $V2Root
try {
    $ErrorActionPreference = "Continue"
    & $UvExe pip install --python $VenvPython pyinstaller *> $InstallLog
    $installRc = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $prevEap
    Pop-Location
}
if ($installRc -ne 0) {
    Write-BuildLogTail -LogPath $InstallLog -Lines 30
    throw ("安装 PyInstaller 失败（退出码: {0}），完整日志: {1}" -f $installRc, $InstallLog)
}

# 6. 调用 PyInstaller 构建单文件无控制台 EXE（工作目录为仓库根）
Write-Host "[构建] 正在调用 PyInstaller 构建部署向导（约需 1-2 分钟，请耐心等待）..." -ForegroundColor Cyan
$PyiLog = Join-Path $BuildRoot "pyinstaller.log"
$PyiArgs = @(
    "-m", "PyInstaller",
    "--noconfirm",
    "--clean",
    "--onefile",
    "--windowed",
    "--name", "deploy_wizard",
    "--distpath", $DistDir,
    "--workpath", $WorkDir,
    "--specpath", $SpecDir,
    "--paths", $AppDir,
    "--add-binary", ("{0};." -f $UvExe),
    "--add-data", ("{0};." -f $ModelSources),
    "--add-data", ("{0};." -f $ReqFile),
    $AppEntry
)

$prevEap = $ErrorActionPreference
Push-Location -LiteralPath $V2Root
try {
    $ErrorActionPreference = "Continue"
    & $VenvPython @PyiArgs *> $PyiLog
    $pyiRc = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $prevEap
    Pop-Location
}

if ($pyiRc -ne 0 -or -not (Test-Path -LiteralPath $BuiltExe)) {
    Write-BuildLogTail -LogPath $PyiLog -Lines 40
    throw ("PyInstaller 构建部署程序失败（退出码: {0}），完整日志: {1}" -f $pyiRc, $PyiLog)
}

# 7. 复制产物到目标路径
$OutParent = Split-Path -Parent $OutputPath
if ($OutParent -and -not (Test-Path -LiteralPath $OutParent)) {
    New-Item -ItemType Directory -Force -Path $OutParent | Out-Null
}
if ([System.IO.Path]::GetFullPath($BuiltExe) -ne $OutputPath) {
    Copy-Item -LiteralPath $BuiltExe -Destination $OutputPath -Force
}

$outInfo = Get-Item -LiteralPath $OutputPath
$outMB = [math]::Round($outInfo.Length / 1MB, 2)
Write-Host ""
Write-Host ("[完成] 部署程序已生成: {0}（{1} MB）" -f $OutputPath, $outMB) -ForegroundColor Green
Write-Host ("       完整构建日志: {0}" -f $PyiLog) -ForegroundColor DarkGray
