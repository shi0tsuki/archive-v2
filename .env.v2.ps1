# 干部人事档案 V2.0 主工程统一环境变量注入脚本
# 使用仓库根下 runtime 目录中的便携 Python 3.12、.venv、llama.cpp 与锁定模型（与客户离线交付包结构一致）
# 严守 C 盘零写入铁律：所有缓存与临时目录全部重定向至仓库根 .cache

$V2Root = $PSScriptRoot
$RuntimeRoot = Join-Path $V2Root "runtime"
$CacheRoot = Join-Path $V2Root ".cache"

# 12 个强制路径重定向环境变量 + 辅助隔离变量
$env:UV_PYTHON_INSTALL_DIR = Join-Path $RuntimeRoot ".python"
$env:UV_CACHE_DIR          = "$CacheRoot\uv"
$env:UV_TOOL_DIR           = "$CacheRoot\uv-tools"
$env:UV_TOOL_BIN_DIR       = "$CacheRoot\uv-bin"
$env:PIP_CACHE_DIR         = "$CacheRoot\pip"
$env:HF_HOME               = "$CacheRoot\hf"
$env:HUGGINGFACE_HUB_CACHE = "$CacheRoot\hf\hub"
$env:MODELSCOPE_CACHE      = "$CacheRoot\modelscope"
$env:XDG_CACHE_HOME        = "$CacheRoot\xdg"
$env:RAPIDOCR_HOME         = "$CacheRoot\rapidocr"
$env:TEMP                  = "$CacheRoot\tmp"
$env:TMP                   = "$CacheRoot\tmp"

# 运行隔离与路径锚点（供 Python 核心模块读取）
$env:UV_LINK_MODE          = "copy"
$env:TORCH_HOME            = "$CacheRoot\torch"
$env:PYTHONUTF8            = "1"
$env:PYTHONNOUSERSITE      = "1"
$env:ARCHIVE_V2_ROOT       = $V2Root
$env:ARCHIVE_P0_ROOT       = $RuntimeRoot
$env:P0_ROOT               = $RuntimeRoot
$env:ARCHIVE_V2_PYTHON     = Join-Path $RuntimeRoot ".venv\Scripts\python.exe"
$env:ARCHIVE_V2_LLAMA_DIR  = Join-Path $RuntimeRoot "bin\llama-cpp"
$env:ARCHIVE_V2_MODELS_DIR = Join-Path $RuntimeRoot "models"

# 自动确保 V2 隔离缓存与运行目录存在
$dirsToEnsure = @(
    $V2Root,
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
    "$V2Root\data",
    "$V2Root\exports",
    "$V2Root\logs"
)

foreach ($dir in $dirsToEnsure) {
    if (-not (Test-Path -LiteralPath $dir)) {
        New-Item -ItemType Directory -Force -Path $dir | Out-Null
    }
}
