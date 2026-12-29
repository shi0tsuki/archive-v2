# 干部人事档案 V2.0 本地可视化复核台启动脚本（支持解压即用与路径自愈）
param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8787,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"

try {
    [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
} catch {}

try {
    $V2Root = Split-Path -Parent $PSScriptRoot
    $RelocScript = Join-Path $PSScriptRoot "relocate_runtime.ps1"
    $EnvScript = Join-Path $V2Root ".env.v2.ps1"

    # 若存在便携运行时，优先执行 1 秒内路径自愈（实现真正解压即用，无需先跑部署脚本）
    if (Test-Path -LiteralPath $RelocScript) {
        & $RelocScript -V2Root $V2Root
    }

    if (-not (Test-Path -LiteralPath $EnvScript)) {
        throw "未找到环境脚本: $EnvScript"
    }

    . $EnvScript

    if (-not $env:ARCHIVE_V2_PYTHON -or -not (Test-Path -LiteralPath $env:ARCHIVE_V2_PYTHON)) {
        throw "未找到便携 Python: $($env:ARCHIVE_V2_PYTHON)。如尚未搭建本地离线运行环境，请先运行 tools\setup_env.ps1。"
    }

    # 检查端口是否可用，如被占用则自动顺延寻找可用端口
    $selectedPort = $Port
    for ($p = $Port; $p -le ($Port + 20); $p++) {
        $inUse = $false
        try {
            $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Parse($BindHost), $p)
            $listener.Start()
            $listener.Stop()
        } catch {
            $inUse = $true
        }
        if (-not $inUse) {
            $selectedPort = $p
            break
        }
    }

    $Url = "http://${BindHost}:${selectedPort}/"

    Write-Host "==================================================" -ForegroundColor Cyan
    Write-Host "  干部人事档案智能整档复核台 V2.0" -ForegroundColor Cyan
    Write-Host "  工作目录: $V2Root"
    Write-Host "  访问地址: $Url" -ForegroundColor Green
    Write-Host "  提示: 请保持此黑窗开启，关闭黑窗即停止服务" -ForegroundColor Yellow
    Write-Host "==================================================" -ForegroundColor Cyan

    if (-not $NoBrowser) {
        # 使用纯本地 TCP 直连探测端口就绪（完全绕过系统代理），就绪后立即打开浏览器
        $openScript = @"
for (`$i = 0; `$i -lt 50; `$i++) {
    Start-Sleep -Milliseconds 250
    try {
        `$tcp = New-Object System.Net.Sockets.TcpClient
        `$ar = `$tcp.BeginConnect('$BindHost', $selectedPort, `$null, `$null)
        if (`$ar.AsyncWaitHandle.WaitOne(200, `$false) -and `$tcp.Connected) {
            `$tcp.Close()
            Start-Process '$Url'
            break
        }
        `$tcp.Close()
    } catch {}
}
"@
        Start-Process -FilePath "powershell.exe" -ArgumentList @("-NoProfile", "-WindowStyle", "Hidden", "-Command", $openScript) | Out-Null
    }

    Set-Location -LiteralPath $V2Root
    $env:PYTHONPATH = $V2Root

    & $env:ARCHIVE_V2_PYTHON -m uvicorn app.api.server:app --host $BindHost --port $selectedPort
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) {
        Write-Host ""
        Write-Host "[错误] 后台服务异常退出 (退出码: $exitCode)" -ForegroundColor Red
        exit $exitCode
    }
} catch {
    Write-Host ""
    Write-Host "[启动失败] $($_.Exception.Message)" -ForegroundColor Red
    exit 1
}
