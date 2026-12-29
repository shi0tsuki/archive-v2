# 干部人事档案智能整档 V2.0 — 开源用户本地离线运行环境一键初始化脚本
# 作用：在 <仓库根>\runtime 下搭建便携 Python 3.12 + .venv + GPU 推理依赖（与客户离线交付包结构一致），
#       并把全部缓存与临时目录重定向到仓库根 .cache 内，不写入 C 盘用户目录。
# 注意：绝不安装 PyTorch；安装后强制卸载可能被连带拉入的 CPU 版 onnxruntime。
# 用法：
#   pwsh -NoProfile -ExecutionPolicy Bypass -File tools\setup_env.ps1
#   pwsh -NoProfile -ExecutionPolicy Bypass -File tools\setup_env.ps1 -P0Root "D:\MyAssets\runtime"

param(
    [string]$P0Root = ""
)

$ErrorActionPreference = "Stop"

try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {}

$RepoRoot = Split-Path -Parent $PSScriptRoot
if (-not $P0Root) {
    $P0Root = Join-Path $RepoRoot "runtime"
}
$P0Root = [System.IO.Path]::GetFullPath($P0Root)
$CacheRoot = Join-Path $RepoRoot ".cache"
$VenvPath = Join-Path $P0Root ".venv"
$VenvPy = Join-Path $VenvPath "Scripts\python.exe"
$ReqFile = Join-Path $RepoRoot "requirements.txt"

Write-Host ""
Write-Host "========================================================" -ForegroundColor Cyan
Write-Host "  干部人事档案智能整档 V2.0 — 本地离线环境初始化" -ForegroundColor Cyan
Write-Host "========================================================" -ForegroundColor Cyan
Write-Host ("  仓库根目录  : {0}" -f $RepoRoot)
Write-Host ("  离线资产目录: {0}" -f $P0Root)
Write-Host ""

$UvCmd = Get-Command "uv" -ErrorAction SilentlyContinue
if (-not $UvCmd) {
    throw "未检测到 uv。请先安装 uv（https://docs.astral.sh/uv/ ，例如：winget install --id=astral-sh.uv）后重新运行本脚本。"
}

if (-not (Test-Path -LiteralPath $ReqFile)) {
    throw "未找到依赖清单文件: $ReqFile"
}

Write-Host "[1/6] 初始化本地隔离目录并重定向缓存/临时目录环境变量..." -ForegroundColor Cyan

# 12 个路径重定向环境变量 + 辅助隔离变量（缓存与临时文件全部落在离线资产目录内）
$env:UV_PYTHON_INSTALL_DIR = Join-Path $P0Root ".python"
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

$env:UV_PYTHON_INSTALL_MIRROR = "https://gh-proxy.com/https://github.com/astral-sh/python-build-standalone/releases/download"
$env:UV_DEFAULT_INDEX      = "https://pypi.tuna.tsinghua.edu.cn/simple"
$env:PIP_INDEX_URL         = "https://pypi.tuna.tsinghua.edu.cn/simple"
$env:UV_LINK_MODE          = "copy"
$env:TORCH_HOME            = Join-Path $CacheRoot "torch"
$env:PYTHONUTF8            = "1"
$env:PYTHONNOUSERSITE      = "1"
$env:P0_ROOT               = $P0Root
$env:ARCHIVE_P0_ROOT       = $P0Root
$env:ARCHIVE_V2_ROOT       = $RepoRoot
$env:ARCHIVE_V2_PYTHON     = $VenvPy
$env:ARCHIVE_V2_LLAMA_DIR  = Join-Path $P0Root "bin\llama-cpp"
$env:ARCHIVE_V2_MODELS_DIR = Join-Path $P0Root "models"

$DirsToEnsure = @(
    $P0Root,
    $env:UV_PYTHON_INSTALL_DIR,
    $CacheRoot,
    $env:UV_CACHE_DIR,
    $env:UV_TOOL_DIR,
    $env:UV_TOOL_BIN_DIR,
    $env:PIP_CACHE_DIR,
    $env:HF_HOME,
    $env:HUGGINGFACE_HUB_CACHE,
    $env:MODELSCOPE_CACHE,
    $env:XDG_CACHE_HOME,
    $env:RAPIDOCR_HOME,
    $env:TMP,
    $env:TORCH_HOME,
    $VenvPath,
    (Join-Path $P0Root "bin\llama-cpp"),
    (Join-Path $P0Root "models\ocr"),
    (Join-Path $P0Root "models\embedding"),
    (Join-Path $P0Root "models\reranker"),
    (Join-Path $P0Root "models\llm"),
    (Join-Path $P0Root "results"),
    (Join-Path $RepoRoot "data"),
    (Join-Path $RepoRoot "exports"),
    (Join-Path $RepoRoot "logs")
)
foreach ($dir in $DirsToEnsure) {
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
    }
}
Write-Host "  -> 隔离目录与重定向环境变量已就绪。" -ForegroundColor DarkGreen

Write-Host "[2/6] 安装便携 Python 3.12 到 $env:UV_PYTHON_INSTALL_DIR ..." -ForegroundColor Cyan
& uv python install 3.12 --install-dir $env:UV_PYTHON_INSTALL_DIR --no-bin
if ($LASTEXITCODE -ne 0) { throw "uv python install 失败，退出码: $LASTEXITCODE" }

Write-Host "[3/6] 创建虚拟环境 $VenvPath ..." -ForegroundColor Cyan
if (-not (Test-Path -LiteralPath $VenvPy)) {
    & uv venv --python 3.12 --managed-python --seed $VenvPath
    if ($LASTEXITCODE -ne 0) { throw "uv venv 失败，退出码: $LASTEXITCODE" }
} else {
    Write-Host "  -> 已存在虚拟环境，跳过创建。" -ForegroundColor DarkGray
}

Write-Host "[4/6] 按 requirements.txt 安装锁定依赖（纯 ONNX Runtime GPU + CUDA 12.x + RapidOCR 3.x 等）..." -ForegroundColor Cyan
& uv pip install --python $VenvPy -r $ReqFile
if ($LASTEXITCODE -ne 0) { throw "uv pip install 失败，退出码: $LASTEXITCODE" }

Write-Host "[5/6] 执行防覆盖清洗：检查并卸载可能被连带拉入的 CPU 版 onnxruntime..." -ForegroundColor Cyan
$ErrorActionPreference = "Continue"
$hasCpuOrt = & $VenvPy -m pip show onnxruntime 2>$null
$hasCpuOrtCode = $LASTEXITCODE
$ErrorActionPreference = "Stop"
if ($hasCpuOrtCode -eq 0 -and $hasCpuOrt) {
    Write-Host "检测到 CPU 版 onnxruntime，立即卸载并重装 onnxruntime-gpu..." -ForegroundColor Yellow
    & uv pip uninstall --python $VenvPy onnxruntime
    if ($LASTEXITCODE -ne 0) { throw "卸载 onnxruntime 失败，退出码: $LASTEXITCODE" }
    & uv pip install --python $VenvPy --reinstall --no-deps "onnxruntime-gpu==1.26.0"
    if ($LASTEXITCODE -ne 0) { throw "重装 onnxruntime-gpu 失败，退出码: $LASTEXITCODE" }
} else {
    Write-Host "未检测到 CPU 版 onnxruntime。" -ForegroundColor Green
}

Write-Host "[6/6] 导入自检（不加载大模型，纯轻量校验）..." -ForegroundColor Cyan
$CheckCode = @'
import sys
import fastapi
import uvicorn
import yaml
import rapidocr
import onnxruntime as ort

if hasattr(ort, "preload_dlls"):
    try:
        ort.preload_dlls()
    except Exception as exc:
        print("preload_dlls warn:", exc)

print("PYTHON:", sys.executable, sys.version.split()[0])
print("fastapi:", fastapi.__version__, "| uvicorn:", uvicorn.__version__, "| rapidocr:", getattr(rapidocr, "__version__", "ok"))
print("ORT:", ort.__version__, "| PROVIDERS:", ort.get_available_providers())
if "CUDAExecutionProvider" not in ort.get_available_providers():
    print("[WARN] 未检测到 CUDAExecutionProvider：请确认已安装 NVIDIA 驱动，或检查 onnxruntime-gpu 安装是否完整。")
'@
$TmpCheckPy = Join-Path (Join-Path $CacheRoot "tmp") "_setup_env_check.py"
[System.IO.File]::WriteAllText($TmpCheckPy, $CheckCode, [System.Text.UTF8Encoding]::new($false))
$CheckRc = 1
try {
    $ErrorActionPreference = "Continue"
    & $VenvPy $TmpCheckPy
    $CheckRc = $LASTEXITCODE
    $ErrorActionPreference = "Stop"
} finally {
    Remove-Item -LiteralPath $TmpCheckPy -Force -ErrorAction SilentlyContinue
}
if ($CheckRc -ne 0) {
    throw "Python 依赖导入自检失败，退出码: $CheckRc"
}

Write-Host ""
Write-Host "========================================================" -ForegroundColor Green
Write-Host "  setup_env.ps1 完成！环境已就绪。" -ForegroundColor Green
Write-Host "========================================================" -ForegroundColor Green
Write-Host ""
Write-Host "后续步骤：" -ForegroundColor Cyan
Write-Host ("  1) 放置推理引擎：将 llama.cpp CUDA 构建的 llama-server.exe 及相关 DLL 复制到")
Write-Host ("     {0}" -f (Join-Path $P0Root "bin\llama-cpp"))
Write-Host ("  2) 下载锁定模型：运行 {0} {1}" -f $VenvPy, (Join-Path $RepoRoot "tools\download_models.py"))
Write-Host ("     模型将保存到 {0}" -f (Join-Path $P0Root "models"))
Write-Host "  3) 启动服务：双击 开始整理V2.bat（或运行 scripts\launch_web.ps1）"
Write-Host "  4) 自检测试：使用上述 .venv 的 python.exe 运行 tests\test_core_cpu.py 与 tests_ui\test_api_smoke.py"
Write-Host ""
