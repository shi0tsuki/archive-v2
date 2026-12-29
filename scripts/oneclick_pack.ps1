# 干部人事档案智能整档 V2.0 — 一键打包（弹窗选目录 + 空间检查 + 自动生成最小部署包 ZIP）
$ErrorActionPreference = "Stop"

try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {}

$V2Root = Split-Path -Parent $PSScriptRoot
$P0Root = Join-Path $V2Root "runtime"
$EnvScript = Join-Path $V2Root ".env.v2.ps1"
$PackScript = Join-Path $PSScriptRoot "package_offline.ps1"
$DefaultOut = Join-Path $V2Root "dist"
if (-not (Test-Path -LiteralPath $DefaultOut)) {
    New-Item -ItemType Directory -Force -Path $DefaultOut | Out-Null
}

if (Test-Path -LiteralPath $EnvScript) {
    . $EnvScript
}

Write-Host "========================================================" -ForegroundColor Cyan
Write-Host "  干部人事档案智能整档 V2.0 — 一键打包" -ForegroundColor Cyan
Write-Host "========================================================" -ForegroundColor Cyan
Write-Host ""

# 1. 调用便携 Python tkinter 弹出原生 Windows 文件夹选择框
$SelectedDir = $DefaultOut
$PyExe = if ($env:ARCHIVE_V2_PYTHON -and (Test-Path -LiteralPath $env:ARCHIVE_V2_PYTHON)) {
    $env:ARCHIVE_V2_PYTHON
} else {
    Join-Path $P0Root ".venv\Scripts\python.exe"
}

if (Test-Path -LiteralPath $PyExe) {
    Write-Host "请在弹出的窗口中选择部署包 ZIP 保存目录（取消将退出打包）..." -ForegroundColor Yellow
    $TmpDir = Join-Path (Join-Path $V2Root ".cache") "tmp"
    if (-not (Test-Path -LiteralPath $TmpDir)) {
        New-Item -ItemType Directory -Force -Path $TmpDir | Out-Null
    }
    $TmpPickPy = Join-Path $TmpDir "_pick_zip_dir.py"
    $PickCode = @'
import sys, os
import tkinter as tk
from tkinter import filedialog
initial = sys.argv[1]
if not os.path.isdir(initial):
    initial = os.path.dirname(initial) or (sys.argv[2] if len(sys.argv) > 2 else "")
root = tk.Tk()
root.withdraw()
root.attributes("-topmost", True)
picked = filedialog.askdirectory(initialdir=initial, title="请选择部署包 ZIP 保存目录")
root.destroy()
print(picked or "")
'@
    [System.IO.File]::WriteAllText($TmpPickPy, $PickCode, [System.Text.UTF8Encoding]::new($false))
    $env:PYTHONUTF8 = "1"
    try {
        $PickedOut = & $PyExe $TmpPickPy $DefaultOut $V2Root 2>&1
        $PickRc = $LASTEXITCODE
    } finally {
        Remove-Item -LiteralPath $TmpPickPy -Force -ErrorAction SilentlyContinue
    }
    if ($PickRc -eq 0) {
        $PickedStr = ($PickedOut | ForEach-Object { $_.ToString() } | Select-Object -Last 1).Trim()
        if ([string]::IsNullOrWhiteSpace($PickedStr)) {
            Write-Host "已取消选择目录，打包已中止。" -ForegroundColor Yellow
            exit 0
        }
        $SelectedDir = [System.IO.Path]::GetFullPath($PickedStr)
    } else {
        Write-Host "[提示] 文件夹选择框不可用，使用默认输出目录: $DefaultOut" -ForegroundColor Yellow
    }
}

Write-Host "  目标输出目录: $SelectedDir" -ForegroundColor Green

# 2. 检查目标盘剩余空间（最小部署包不含运行时资产，仅需 >= 1 GB 用于暂存与 ZIP 成品）
$DriveRoot = [System.IO.Path]::GetPathRoot($SelectedDir)
$DriveLetter = $DriveRoot.TrimEnd("\", ":")
$Disk = Get-PSDrive -Name $DriveLetter -ErrorAction SilentlyContinue
if ($Disk) {
    $FreeGB = [math]::Round($Disk.Free / 1GB, 2)
    Write-Host "  磁盘 ${DriveLetter}: 剩余空间: ${FreeGB} GB（建议 >= 1 GB）"
    if ($FreeGB -lt 1.0) {
        Write-Host ""
        Write-Host "[错误] 目标盘 ${DriveLetter}: 剩余空间仅 ${FreeGB} GB，低于安全阈值 1 GB！" -ForegroundColor Red
        Write-Host "       打包过程需要存放部署程序与源码暂存目录及 ZIP 成品（合计约 0.2 GB）。" -ForegroundColor Red
        Write-Host "       请清理空间或改选其他磁盘后重试。" -ForegroundColor Red
        exit 2
    }
}

Write-Host ""

# 3. 执行正式打包（构建最小部署包 ZIP 并自动清理暂存目录）
& $PackScript -ZipOutputDir $SelectedDir
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

Write-Host ""
$OpenAns = Read-Host "是否立即打开成品 ZIP 所在文件夹？(Y/N，直接回车默认打开)"
if ([string]::IsNullOrWhiteSpace($OpenAns) -or $OpenAns.Trim().ToUpper() -eq "Y") {
    Start-Process "explorer.exe" -ArgumentList @($SelectedDir)
}

exit 0
