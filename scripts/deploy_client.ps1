# 干部人事档案智能整档 V2.0 客户一键部署与环境体检脚本
param(
    [switch]$NoShortcut,
    [switch]$NoLaunch
)

$ErrorActionPreference = "Stop"

try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {}

$V2Root = Split-Path -Parent $PSScriptRoot
$RelocScript = Join-Path $PSScriptRoot "relocate_runtime.ps1"
$EnvScript = Join-Path $V2Root ".env.v2.ps1"
$LaunchBat = Join-Path $V2Root "开始整理V2.bat"

$PassCount = 0
$WarnCount = 0
$FailCount = 0

function Report-Pass([string]$Msg) {
    $script:PassCount++
    Write-Host "  [PASS] $Msg" -ForegroundColor Green
}
function Report-Warn([string]$Msg) {
    $script:WarnCount++
    Write-Host "  [WARN] $Msg" -ForegroundColor Yellow
}
function Report-Fail([string]$Msg) {
    $script:FailCount++
    Write-Host "  [FAIL] $Msg" -ForegroundColor Red
}

Write-Host ""
Write-Host "========================================================" -ForegroundColor Cyan
Write-Host "   干部人事档案智能整档 V2.0 — 一键部署与离线环境体检" -ForegroundColor Cyan
Write-Host "========================================================" -ForegroundColor Cyan
Write-Host "  当前目录: $V2Root"
Write-Host ""

# ---------- 第 1 步：路径自愈与本地隔离目录初始化 ----------
Write-Host "[1/4] 正在执行便携 Python 路径自愈与隔离目录初始化..." -ForegroundColor Cyan
try {
    if (-not (Test-Path -LiteralPath $RelocScript)) {
        throw "未找到路径自愈脚本: $RelocScript"
    }
    & $RelocScript -V2Root $V2Root -VerifyImports
    if (-not (Test-Path -LiteralPath $EnvScript)) {
        throw "未找到环境脚本: $EnvScript"
    }
    . $EnvScript
    Report-Pass "便携 Python 重定位、核心依赖导入与零 C 盘隔离目录初始化完成"
} catch {
    Report-Fail "便携 Python 自愈/导入失败: $($_.Exception.Message)"
}

Write-Host ""

# ---------- 第 2 步：硬件（GPU/显存/CUDA）、依赖包与锁定模型体检 ----------
Write-Host "[2/4] 正在执行硬件与离线模型完整性体检..." -ForegroundColor Cyan

# 2.1 NVIDIA 独显 / 显存 / 驱动
$NvidiaSmiExe = $null
$NvidiaCmd = Get-Command "nvidia-smi" -ErrorAction SilentlyContinue
if ($NvidiaCmd) {
    $NvidiaSmiExe = if ($NvidiaCmd.Source) { $NvidiaCmd.Source } else { $NvidiaCmd.Path }
}
if (-not $NvidiaSmiExe) {
    $SysSmi = "C:\Windows\System32\nvidia-smi.exe"
    if (Test-Path -LiteralPath $SysSmi) {
        $NvidiaSmiExe = $SysSmi
    }
}
if (-not $NvidiaSmiExe) {
    Report-Fail "未检测到 nvidia-smi（请确认已安装 NVIDIA 独显及官方驱动）"
} else {
    try {
        $GpuCsv = & $NvidiaSmiExe --query-gpu=name,memory.total,driver_version --format=csv,noheader,nounits 2>&1
        if ($LASTEXITCODE -ne 0 -or -not $GpuCsv) {
            Report-Fail "nvidia-smi 执行异常: $GpuCsv"
        } else {
            $FirstGpu = ($GpuCsv | Select-Object -First 1).ToString().Trim()
            $Parts = $FirstGpu -split ","
            $GpuName = $Parts[0].Trim()
            $VramMiB = 0
            [void][int]::TryParse($Parts[1].Trim(), [ref]$VramMiB)
            $DriverVer = if ($Parts.Count -ge 3) { $Parts[2].Trim() } else { "未知" }

            # 提取 CUDA 最高支持版本（兼容旧版 CUDA Version 与新版驱动 CUDA UMD Version）
            $CudaVer = "未知"
            $SmiBanner = (& $NvidiaSmiExe 2>&1) -join "`n"
            if ($SmiBanner -match "CUDA(?:\s+UMD)?\s+Version:\s*([0-9\.]+)") {
                $CudaVer = $Matches[1]
            }

            if ($VramMiB -lt 7500) {
                Report-Warn "检测到独显: $GpuName | 显存 ${VramMiB} MiB (<7500 MiB，大批量处理可能受限) | 驱动 $DriverVer | CUDA $CudaVer"
            } else {
                Report-Pass "检测到独显: $GpuName | 显存 ${VramMiB} MiB | 驱动 $DriverVer | CUDA $CudaVer"
            }
        }
    } catch {
        Report-Fail "显卡检测异常: $($_.Exception.Message)"
    }
}

# 2.2 llama-server.exe 与 4 个锁定模型完整性校验
$RuntimeDir = if ($env:ARCHIVE_P0_ROOT) { $env:ARCHIVE_P0_ROOT } else { Join-Path $V2Root "runtime" }
$ExpectedAssets = @(
    @{ Label = "llama-server.exe 推理引擎";    Rel = "bin\llama-cpp\llama-server.exe"; MinMB = 0.005 },
    @{ Label = "PP-OCRv5 mobile 检测模型";     Rel = "models\ocr\PP-OCRv5\det\ch_PP-OCRv5_det_mobile.onnx"; MinMB = 3.0 },
    @{ Label = "PP-OCRv5 mobile 识别模型";     Rel = "models\ocr\PP-OCRv5\rec\ch_PP-OCRv5_rec_mobile.onnx"; MinMB = 10.0 },
    @{ Label = "bge-small-zh-v1.5 向量模型";   Rel = "models\embedding\bge-small-zh-v1.5\onnx\model.onnx"; MinMB = 50.0 },
    @{ Label = "bge-reranker-v2-m3 重排模型";  Rel = "models\reranker\bge-reranker-v2-m3-ONNX\onnx\model_fp16.onnx"; MinMB = 500.0 },
    @{ Label = "Qwen3-4B-Instruct 精判大模型"; Rel = "models\llm\Qwen3-4B-Instruct-2507-Q4_K_M.gguf"; MinMB = 1800.0 }
)
$MissingAssets = @()
foreach ($asset in $ExpectedAssets) {
    $p = Join-Path $RuntimeDir $asset.Rel
    if (-not (Test-Path -LiteralPath $p)) {
        $MissingAssets += "$($asset.Label) (缺失: $($asset.Rel))"
    } else {
        $mb = (Get-Item -LiteralPath $p).Length / 1MB
        if ($mb -lt $asset.MinMB) {
            $MissingAssets += "$($asset.Label) (文件疑似损坏: $([math]::Round($mb, 2)) MB)"
        }
    }
}
if ($MissingAssets.Count -eq 0) {
    Report-Pass "llama-server.exe 与 4 个锁定模型（PP-OCRv5 mobile / bge-small / bge-reranker / Qwen3-4B）文件完整"
} else {
    Report-Fail ("离线模型/引擎不完整: " + ($MissingAssets -join "；"))
}

# 2.3 onnxruntime-gpu CUDAExecutionProvider + 关键依赖深度检查（使用临时 .py 文件规避 PS 5.1 -c 引号问题）
if ($env:ARCHIVE_V2_PYTHON -and (Test-Path -LiteralPath $env:ARCHIVE_V2_PYTHON)) {
    try {
        $env:PYTHONPATH = $V2Root
        $TmpDir = Join-Path (Join-Path $V2Root ".cache") "tmp"
        if (-not (Test-Path -LiteralPath $TmpDir)) {
            New-Item -ItemType Directory -Force -Path $TmpDir | Out-Null
        }
        $TmpProbePy = Join-Path $TmpDir "_deploy_cuda_probe.py"
        $ProbePy = @'
import json, sys
from app.core.ocr import preload_cuda_and_verify
cuda_info = preload_cuda_and_verify()
pkgs = {}
for name in ("fastapi", "uvicorn", "rapidocr", "img2pdf", "yaml", "tokenizers"):
    m = __import__(name)
    pkgs[name] = getattr(m, "__version__", "ok")
out = {"cuda": cuda_info, "pkgs": pkgs}
print(json.dumps(out, ensure_ascii=False))
if not cuda_info.get("has_cuda"):
    sys.exit(3)
'@
        [System.IO.File]::WriteAllText($TmpProbePy, $ProbePy, [System.Text.UTF8Encoding]::new($false))
        $prevEap = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            $ProbeOut = & $env:ARCHIVE_V2_PYTHON $TmpProbePy 2>&1
            $ProbeRc = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $prevEap
            Remove-Item -LiteralPath $TmpProbePy -Force -ErrorAction SilentlyContinue
        }
        $JsonLine = ($ProbeOut | ForEach-Object { $_.ToString() } | Where-Object { $_ -match "^\{" } | Select-Object -Last 1)
        if ($ProbeRc -eq 0 -and $JsonLine) {
            $Info = $JsonLine | ConvertFrom-Json
            $OrtVer = $Info.cuda.ort_version
            $ProvStr = ($Info.cuda.available_providers -join ", ")
            Report-Pass "onnxruntime-gpu $OrtVer | CUDAExecutionProvider 可用 ($ProvStr)"
            Report-Pass ("核心组件就绪: fastapi {0}, uvicorn {1}, rapidocr {2}, img2pdf {3}, tokenizers {4}" -f $Info.pkgs.fastapi, $Info.pkgs.uvicorn, $Info.pkgs.rapidocr, $Info.pkgs.img2pdf, $Info.pkgs.tokenizers)
        } else {
            Report-Fail "CUDAExecutionProvider 不可用或依赖导入失败 (EXIT=$ProbeRc): $(($ProbeOut | ForEach-Object { $_.ToString() }) -join ' ')"
        }
    } catch {
        Report-Fail "Python GPU 体检执行异常: $($_.Exception.Message)"
    }
} else {
    Report-Fail "未找到便携 Python，跳过 CUDAExecutionProvider 校验"
}

Write-Host ""

# ---------- 第 3 步：创建桌面快捷方式 ----------
Write-Host "[3/4] 桌面快捷方式配置..." -ForegroundColor Cyan
if ($NoShortcut) {
    Write-Host "  [SKIP] 已传入 -NoShortcut，跳过创建桌面快捷方式。" -ForegroundColor DarkGray
} elseif ($FailCount -gt 0) {
    Report-Warn "存在未通过的体检项，暂不创建桌面快捷方式。"
} elseif (-not (Test-Path -LiteralPath $LaunchBat)) {
    Report-Fail "未找到启动入口: $LaunchBat"
} else {
    try {
        $DesktopDir = [Environment]::GetFolderPath("Desktop")
        $ShortcutPath = Join-Path $DesktopDir "干部人事档案智能整档 V2.0.lnk"
        $WshShell = New-Object -ComObject WScript.Shell
        $Shortcut = $WshShell.CreateShortcut($ShortcutPath)
        $Shortcut.TargetPath = $LaunchBat
        $Shortcut.WorkingDirectory = $V2Root
        $Shortcut.Description = "干部人事档案智能整档复核台 V2.0（本地离线）"
        $Shortcut.Save()
        Report-Pass "已创建桌面快捷方式: $ShortcutPath"
    } catch {
        Report-Warn "创建桌面快捷方式失败（不影响使用，可直接双击开始整理V2.bat）: $($_.Exception.Message)"
    }
}

Write-Host ""

# ---------- 第 4 步：体检总结与可选启动 ----------
Write-Host "[4/4] 体检结果汇总" -ForegroundColor Cyan
Write-Host "--------------------------------------------------------"
Write-Host ("  通过: {0} 项 | 警告: {1} 项 | 失败: {2} 项" -f $PassCount, $WarnCount, $FailCount) -ForegroundColor $(if ($FailCount -gt 0) { "Red" } elseif ($WarnCount -gt 0) { "Yellow" } else { "Green" })

if ($FailCount -gt 0) {
    Write-Host "  结论: 环境体检存在阻塞项，请按上方 [FAIL] 提示排查后再启动。" -ForegroundColor Red
    Write-Host "--------------------------------------------------------"
    exit 1
}

if ($WarnCount -gt 0) {
    Write-Host "  结论: 基本环境就绪（含警告项，可正常运行，请关注上方 [WARN] 提示）。" -ForegroundColor Yellow
} else {
    Write-Host "  结论: 全部体检通过！已准备好离线运行干部人事档案智能整档 V2.0。" -ForegroundColor Green
}
Write-Host "--------------------------------------------------------"

if (-not $NoLaunch) {
    Write-Host ""
    $Ans = Read-Host "是否立即启动可视化复核台？(Y/N，直接回车默认启动)"
    if ([string]::IsNullOrWhiteSpace($Ans) -or $Ans.Trim().ToUpper() -eq "Y") {
        & (Join-Path $PSScriptRoot "launch_web.ps1")
        exit $LASTEXITCODE
    }
}

exit 0
