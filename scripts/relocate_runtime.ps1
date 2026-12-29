# 干部人事档案 V2.0 便携 Python 运行时路径自愈脚本（UTF-8 with BOM + CRLF）
# 职责：
#   1. 初始化本地隔离目录（.cache / data / exports / logs），严禁写入 C 盘；
#   2. 若处于离线交付包结构（存在 runtime\.python 与 runtime\.venv），自动完成：
#      - 探测真实 CPython 3.12 目录（自动跳过 Junction/符号链接）；
#      - 若检测到 uv 硬编码启动器（python.exe/pythonw.exe 体积 < 80KB）或缺失运行时 DLL，
#        自动从真实 CPython 目录拷贝标准启动器与 python3/312/vcruntime140 DLL 到 runtime\.venv\Scripts\；
#      - 将 runtime\.venv\pyvenv.cfg 的 home = 行重写为当前真实路径（UTF-8 无 BOM + CRLF）；
#   3. 可选 -VerifyImports 执行完整包导入校验（fastapi/uvicorn/onnxruntime/rapidocr/img2pdf/yaml/tkinter）。

param(
    [string]$V2Root = "",
    [switch]$VerifyImports,
    [switch]$Quiet
)

$ErrorActionPreference = "Stop"

try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {}

if (-not $V2Root) {
    $V2Root = Split-Path -Parent $PSScriptRoot
}
$V2Root = [System.IO.Path]::GetFullPath($V2Root)

function Write-RelocLog {
    param([string]$Msg, [string]$Color = "Gray")
    if (-not $Quiet) {
        Write-Host $Msg -ForegroundColor $Color
    }
}

# 1. 确保本地隔离缓存与运行目录存在（严守 C 盘零写入）
$CacheRoot = Join-Path $V2Root ".cache"
$DirsToEnsure = @(
    $CacheRoot,
    (Join-Path $CacheRoot "uv"),
    (Join-Path $CacheRoot "uv-tools"),
    (Join-Path $CacheRoot "uv-bin"),
    (Join-Path $CacheRoot "pip"),
    (Join-Path $CacheRoot "hf"),
    (Join-Path $CacheRoot "hf\hub"),
    (Join-Path $CacheRoot "modelscope"),
    (Join-Path $CacheRoot "xdg"),
    (Join-Path $CacheRoot "rapidocr"),
    (Join-Path $CacheRoot "tmp"),
    (Join-Path $CacheRoot "torch"),
    (Join-Path $V2Root "data"),
    (Join-Path $V2Root "exports"),
    (Join-Path $V2Root "logs")
)
foreach ($d in $DirsToEnsure) {
    if (-not (Test-Path -LiteralPath $d)) {
        New-Item -ItemType Directory -Force -Path $d | Out-Null
    }
}

# 提前重定向关键环境变量，避免后续自检触发任何 C 盘写入
$env:UV_CACHE_DIR          = Join-Path $CacheRoot "uv"
$env:UV_TOOL_DIR           = Join-Path $CacheRoot "uv-tools"
$env:UV_TOOL_BIN_DIR       = Join-Path $CacheRoot "uv-bin"
$env:PIP_CACHE_DIR         = Join-Path $CacheRoot "pip"
$env:HF_HOME               = Join-Path $CacheRoot "hf"
$env:HUGGINGFACE_HUB_CACHE = Join-Path $CacheRoot "hf\hub"
$env:MODELSCOPE_CACHE      = Join-Path $CacheRoot "modelscope"
$env:XDG_CACHE_HOME        = Join-Path $CacheRoot "xdg"
$env:RAPIDOCR_HOME         = Join-Path $CacheRoot "rapidocr"
$env:TEMP                  = Join-Path $CacheRoot "tmp"
$env:TMP                   = Join-Path $CacheRoot "tmp"
$env:TORCH_HOME            = Join-Path $CacheRoot "torch"
$env:PYTHONUTF8            = "1"
$env:PYTHONNOUSERSITE      = "1"

# 2. 检查是否处于客户离线交付包（存在 runtime\.python 与 runtime\.venv）
$RuntimeRoot = Join-Path $V2Root "runtime"
$PyBaseRoot  = Join-Path $RuntimeRoot ".python"
$VenvRoot    = Join-Path $RuntimeRoot ".venv"
$PyvenvCfg   = Join-Path $VenvRoot "pyvenv.cfg"
$ScriptsDir  = Join-Path $VenvRoot "Scripts"

if (-not (Test-Path -LiteralPath $PyBaseRoot) -or -not (Test-Path -LiteralPath $VenvRoot)) {
    Write-RelocLog "[INFO] 未检测到 runtime 便携目录，跳过路径自愈（开发模式）。" "DarkGray"
    return
}

# 定位真实 CPython 3.12 目录（排除 Junction / 符号链接，优先选具体版本号目录）
$Candidates = Get-ChildItem -LiteralPath $PyBaseRoot -Directory -Force | Where-Object {
    ($_.Name -like "cpython-3.12*-windows-x86_64-none") -and
    (-not ($_.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) -and
    (Test-Path -LiteralPath (Join-Path $_.FullName "python.exe")) -and
    (Test-Path -LiteralPath (Join-Path $_.FullName "python312.dll"))
} | Sort-Object Name -Descending

if (-not $Candidates -or $Candidates.Count -eq 0) {
    # 兜底：若只存在带链接目录但目标有效，则回退检查所有含 python.exe 的目录
    $Candidates = Get-ChildItem -LiteralPath $PyBaseRoot -Directory -Force | Where-Object {
        ($_.Name -like "cpython-3.12*") -and
        (Test-Path -LiteralPath (Join-Path $_.FullName "python.exe")) -and
        (Test-Path -LiteralPath (Join-Path $_.FullName "python312.dll"))
    } | Sort-Object Name -Descending
}

if (-not $Candidates -or $Candidates.Count -eq 0) {
    throw "未在 $PyBaseRoot 中找到有效的便携 CPython 3.12 运行目录。"
}

$RealPythonDir = $Candidates[0].FullName
$env:UV_PYTHON_INSTALL_DIR = $PyBaseRoot
$env:ARCHIVE_V2_ROOT       = $V2Root
$env:ARCHIVE_P0_ROOT       = $RuntimeRoot
$env:P0_ROOT               = $RuntimeRoot
$env:ARCHIVE_V2_PYTHON     = Join-Path $ScriptsDir "python.exe"
$env:ARCHIVE_V2_LLAMA_DIR  = Join-Path $RuntimeRoot "bin\llama-cpp"
$env:ARCHIVE_V2_MODELS_DIR = Join-Path $RuntimeRoot "models"

if (-not (Test-Path -LiteralPath $ScriptsDir)) {
    New-Item -ItemType Directory -Force -Path $ScriptsDir | Out-Null
}

# 3. 修复 uv 生成的硬编码 trampoline 启动器（替换为标准 CPython 启动器 + 核心 DLL，确保任意盘符/中文路径 100% 遵循 pyvenv.cfg）
$RequiredBins = @(
    "python.exe",
    "pythonw.exe",
    "python3.dll",
    "python312.dll",
    "vcruntime140.dll",
    "vcruntime140_1.dll"
)
$LauncherPatched = $false
foreach ($binName in $RequiredBins) {
    $srcBin = Join-Path $RealPythonDir $binName
    $dstBin = Join-Path $ScriptsDir $binName
    if (-not (Test-Path -LiteralPath $srcBin)) { continue }
    $srcInfo = Get-Item -LiteralPath $srcBin
    $needCopy = $false
    if (-not (Test-Path -LiteralPath $dstBin)) {
        $needCopy = $true
    } else {
        $dstInfo = Get-Item -LiteralPath $dstBin
        if ($binName -in @("python.exe", "pythonw.exe")) {
            # uv trampoline 约 47KB，标准 CPython 启动器约 90-92KB；大小不一致即替换
            if ($dstInfo.Length -ne $srcInfo.Length) {
                $needCopy = $true
            }
        } elseif ($dstInfo.Length -ne $srcInfo.Length) {
            $needCopy = $true
        }
    }
    if ($needCopy) {
        Copy-Item -LiteralPath $srcBin -Destination $dstBin -Force
        $LauncherPatched = $true
    }
}

# 4. 校验并重写 pyvenv.cfg 的 home = ... 为当前真实路径（UTF-8 无 BOM + CRLF）
$Utf8NoBom = [System.Text.UTF8Encoding]::new($false)
$NeedRewriteCfg = $false
$NewLines = @()

if (-not (Test-Path -LiteralPath $PyvenvCfg)) {
    $NeedRewriteCfg = $true
    $NewLines = @(
        "home = $RealPythonDir",
        "implementation = CPython",
        "uv = 0.12.20",
        "version_info = 3.12",
        "include-system-site-packages = false",
        "seed = true"
    )
} else {
    $RawText = [System.IO.File]::ReadAllText($PyvenvCfg, $Utf8NoBom)
    $ExistingLines = $RawText -split "\r?\n"
    $FoundHome = $false
    foreach ($line in $ExistingLines) {
        if ($line -eq "" -and $NewLines.Count -gt 0 -and $line -eq $ExistingLines[-1]) {
            continue
        }
        if ($line -match "^\s*home\s*=") {
            $FoundHome = $true
            $CurrentHome = ($line -replace "^\s*home\s*=\s*", "").Trim()
            if ($CurrentHome -ne $RealPythonDir) {
                $NeedRewriteCfg = $true
            }
            $NewLines += "home = $RealPythonDir"
        } elseif ($line.Trim() -ne "") {
            $NewLines += $line.TrimEnd()
        }
    }
    if (-not $FoundHome) {
        $NeedRewriteCfg = $true
        $NewLines = @("home = $RealPythonDir") + $NewLines
    }
    # 顺带规范换行符为 CRLF
    if ($RawText -notmatch "\r\n") {
        $NeedRewriteCfg = $true
    }
}

if ($NeedRewriteCfg) {
    $CfgContent = ($NewLines -join "`r`n") + "`r`n"
    [System.IO.File]::WriteAllText($PyvenvCfg, $CfgContent, $Utf8NoBom)
}

if ($LauncherPatched -or $NeedRewriteCfg) {
    Write-RelocLog "[OK] 便携 Python 路径已自愈 -> $RealPythonDir" "Green"
} else {
    Write-RelocLog "[OK] 便携 Python 路径校验正常 -> $RealPythonDir" "DarkGreen"
}

# 5. 可选：深度验证基础路径与核心依赖包导入（写临时 .py 文件执行，彻底规避 PS 5.1 -c 吞双引号 Bug）
if ($VerifyImports) {
    $VenvPy = Join-Path $ScriptsDir "python.exe"
    $TmpPy = Join-Path (Join-Path $CacheRoot "tmp") "_reloc_verify_imports.py"
    $CheckCode = @'
import json, os, sys
expected_base = os.path.normcase(os.path.normpath(sys.argv[1]))
actual_base = os.path.normcase(os.path.normpath(sys.base_prefix))
mods = ["fastapi", "uvicorn", "onnxruntime", "rapidocr", "img2pdf", "yaml", "tokenizers", "tkinter"]
results = {}
missing = []
for m in mods:
    try:
        mod = __import__(m)
        results[m] = getattr(mod, "__version__", "ok")
    except Exception as exc:
        results[m] = f"ERR: {exc}"
        missing.append(m)
print(json.dumps({
    "executable": sys.executable,
    "prefix": sys.prefix,
    "base_prefix": sys.base_prefix,
    "base_match": actual_base == expected_base,
    "modules": results,
    "missing": missing,
}, ensure_ascii=False))
if missing or actual_base != expected_base:
    sys.exit(2)
'@
    [System.IO.File]::WriteAllText($TmpPy, $CheckCode, $Utf8NoBom)
    try {
        $CheckOut = & $VenvPy $TmpPy $RealPythonDir 2>&1
        $CheckRc = $LASTEXITCODE
    } finally {
        Remove-Item -LiteralPath $TmpPy -Force -ErrorAction SilentlyContinue
    }
    if ($CheckRc -ne 0) {
        Write-RelocLog "[FAIL] 便携 Python 自检未通过: $($CheckOut -join ' ')" "Red"
        throw "便携 Python 运行时导入校验失败，请检查解压是否完整。"
    }
    Write-RelocLog "[OK] 便携 Python 核心模块导入全部通过（含 fastapi/uvicorn/onnxruntime/rapidocr/img2pdf/yaml/tokenizers/tkinter）。" "Green"
}
